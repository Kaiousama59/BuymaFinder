from __future__ import annotations

import csv
import json
import re
import unicodedata
from dataclasses import replace
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import unquote

from buymafinder.core.listing_models import ListingSettings
from buymafinder.core.models import Product
from buymafinder.services.listing_preparer import prepare_listing_package


class CandidatePreparationError(ValueError):
    """Raised when a candidate cannot be converted without guessing listing data."""


def _w(*path: str) -> tuple[str, ...]:
    return ("レディースファッション", *path)


def _m(*path: str) -> tuple[str, ...]:
    return ("メンズファッション", *path)


# Bags default to the women's category regardless of which gendered source
# collection they were scraped from: bag styles (pouches, totes, clutches)
# sell better listed as women's on BUYMA even when the supplier files them
# under menswear. A target_override still wins if one is set explicitly.
# "HOBO"/"SLING"/"CARRY ALL"/"CARRYALL" are generic bag-shape names;
# "FLAMENCO"/"BILBAO"/"RODEO" are brand-specific bag-line names (Loewe,
# Loewe, Balenciaga respectively) — none of these were previously
# recognized at all (confirmed live: "Rodeo Hobo M"/"Convertible Sling"/
# "Mini Flamenco Tasche"/"Medium Bilbao Bucket"/"Bel Air Carry All Mini"
# all fell through to the generic LEATHER catch-all for lack of any
# recognized bag word).
_BAG_KEYWORDS = (
    "BAG", "HANDBAG", "TOTE", "CLUTCH", "POUCH", "VANITY", "DUFFLE", "DUFFEL", "BAGUETTE",
    "HOBO", "SLING", "CARRY ALL", "CARRYALL", "FLAMENCO", "BILBAO", "RODEO",
    # "DUSTBAG" is one glued-together word (a storage pouch sold separately
    # from its original bag), so the plain "BAG" keyword's word-boundary
    # match never catches it — confirmed live: a Bottega Veneta "Medium
    # Intrecciato Dustbag in Tannin leather" fell all the way through to
    # the generic LEATHER catch-all below and was published as a leather
    # JACKET, the exact same failure mode already documented above for
    # Rodeo/Sling/Flamenco/Bilbao, just with a different unrecognized word.
    "DUSTBAG", "DUST BAG",
)


# Each rule is (keywords, japanese_type, women_category_path, men_category_path).
# The men's and women's BUYMA category trees use different level-2/level-3 names
# (e.g. women's "ブーツ" is its own top-level branch with subtypes; men's is a
# single "靴・ブーツ・サンダル > ブーツ" leaf), so the two paths are looked up
# independently rather than swapping just the top-level label. A men's path of
# None means no reviewed equivalent exists yet; classify_product raises rather
# than guessing one.
_PRODUCT_RULES = (
    # Footwear/bag product-type keywords are checked before the generic
    # material keywords below (e.g. "LEATHER") on purpose: a product like
    # "Black Leather Duchesse Pumps" contains "LEATHER" but is shoes, not a
    # leather jacket, so the more specific product-type match must win.
    (("PUMPS",), "パンプス", _w("靴・シューズ", "パンプス"), None),
    # "SLIDER" is flannels.com's term for slide sandals.
    # "SLIPPER"/"THONG" added after a "Babylone thong slippers" was
    # misclassified as a leather jacket (confirmed live): a thong slipper is
    # the same open-toe sandal style as the other keywords in this rule, and
    # BUYMA has no separate slipper leaf under 靴・シューズ. "SABOT" added
    # for the same reason after a "Pebble Sabot" (a backless mule/clog) was
    # also misclassified.
    # "SLIDE" (bare, not just "SLIDER") is the same backless-sandal style
    # (confirmed live: a "Fur Slide" item had no other recognized shoe word
    # and fell through to the generic LEATHER catch-all).
    # "CLOG" had no recognized shoe word at all (confirmed live: two
    # Bottega Veneta "Gondola ... clogs" listings fell all the way through
    # to the generic LEATHER catch-all below and were categorized as
    # leather jackets) — grouped with "SABOT" (French for clog), the
    # closest already-reviewed style this backless wooden-soled shoe maps to.
    (("FLIP-FLOP", "FLIP FLOP", "SANDAL", "MULE", "SLIDER", "SLIDE", "SLIPPER", "THONG", "SABOT", "CLOG"), "サンダル・ミュール", _w("靴・シューズ", "サンダル・ミュール"), _m("靴・ブーツ・サンダル", "サンダル")),
    # "TRAINERS" is the British-English term for sneakers, used by UK sites (e.g. flannels.com).
    # "SNEAKS" is a shortened slang spelling (confirmed live: labelsfashion.com's
    # own "Scarpe In Pelle - Jumbolace Low Sneaks" name has no "-er" suffix
    # for the \bSNEAKERS?\b regex to match, so it fell through past this rule
    # to the generic PELLE/LEATHER catch-all below, misclassifying a sneaker
    # as a leather jacket). "JUMBOLACE" is Rick Owens' own sneaker line name,
    # added as a second, brand-specific safety net for the same reason.
    # "RUNNER" is Loewe's own sneaker line name (e.g. "Ballet Runner 2.0
    # Leather" — confirmed live: the source name's own "Leather" word
    # matched the generic LEATHER catch-all instead, same failure mode).
    # "TRIPLE S" is Balenciaga's own sneaker model name, with no generic
    # shoe word at all in some source listings (confirmed live:
    # "Triple S 2 Gradient/w" was unclassified entirely, while a sibling
    # listing of the same model happened to also say "Sneaker" and matched
    # fine — this model name is unambiguously always a sneaker).
    (("SNEAKER", "TRAINER", "SNEAKS", "JUMBOLACE", "RUNNER", "TRIPLE S"), "スニーカー", _w("靴・シューズ", "スニーカー"), _m("靴・ブーツ・サンダル", "スニーカー")),
    (("SLIP-ON", "SLIP ON", "SLIPON"), "スリッポン", _w("靴・シューズ", "スリッポン"), None),
    (("RAIN BOOT",), "レインブーツ", _w("ブーツ", "レインブーツ"), _m("靴・ブーツ・サンダル", "ブーツ")),
    # "BOOTIE" is the same short-boot style as "ANKLE BOOT" (confirmed live:
    # "Avenue Bootie"/"Bobine Chelsea Bootie" both fell through to the
    # generic LEATHER catch-all for lacking any other recognized shoe word).
    (("ANKLE BOOT", "BOOTIE"), "ショートブーツ・ブーティ", _w("ブーツ", "ショートブーツ・ブーティ"), _m("靴・ブーツ・サンダル", "ブーツ")),
    (("KNEE BOOT", "OVER-THE-KNEE", "OVER THE KNEE"), "ロングブーツ", _w("ブーツ", "ロングブーツ"), _m("靴・ブーツ・サンダル", "ブーツ")),
    # japanese_type is "ブーツ", not "ブーツその他": that suffix is only
    # BUYMA's own catch-all category-leaf name (still used correctly in the
    # category path below) and reads awkwardly if it leaks into the
    # generated title/description text.
    # "STIVALE"/"STIVALI" is Italian for boot(s) (confirmed live: "Stivali
    # In Pelle - Sneakwaders" had no English boot keyword and fell through
    # to the generic LEATHER catch-all).
    (("BOOT", "STIVALE", "STIVALI"), "ブーツ", _w("ブーツ", "ブーツその他"), _m("靴・ブーツ・サンダル", "ブーツ")),
    # Bare "OXFORD" deliberately excluded: it's a common cotton-weave fabric
    # name ("Oxford cotton" shirting), not just a shoe style, and a plain
    # substring match would misclassify a shirt as Oxford shoes (confirmed
    # live: a "Camicia...in Oxford di Cotone" shirt was misclassified this way).
    # "LACE-UP SHOE"/"LACE UP SHOE" also routed here: BUYMA's own category
    # picker has no dedicated lace-up-shoe leaf, and a lace-up shoe is the
    # same style family as an Oxford, so this is the closest reviewed match
    # (confirmed live against BUYMA's own category picker: no "レースアップ
    # シューズ" option exists under 靴・シューズ). Checked before the generic
    # LEATHER rule below, same reasoning as the belt/coin-purse/keychain
    # rules above: a "Lace-Up Shoes in Calf Nappa Leather" product's own
    # material text would otherwise false-match as a leather jacket
    # (confirmed live: a LOEWE "Black Pebble Soft Lace-Up Shoes in Calf
    # Nappa Leather" was misclassified this way).
    # "DERBY" added after a "Bobine Derby shoes in brushed calfskin leather"
    # was misclassified as a leather jacket (confirmed live): a Derby is the
    # same lace-up dress-shoe style family as an Oxford, and BUYMA has no
    # separate Derby leaf, same reasoning as the LACE-UP SHOE addition above.
    # "MOCCASIN"/"MOCASSIN"/"MOCASIN" (English/French/labelsfashion.com's own
    # single-c spelling) are all the same slip-on loafer-style shoe as the
    # rest of this rule (confirmed live: a "Smooth Leather Moccasins" item
    # fell through past this rule to the generic LEATHER catch-all below,
    # misclassified as a leather jacket).
    # "BOAT SHOE"/"BOATSHOE" are the same loafer-family style (confirmed
    # live: "Campo Boat Shoe"/"Campo Boatshoe"/"Rambla Boatshoe" all fell
    # through to the generic LEATHER catch-all).
    (("LOAFER", "OXFORD SHOE", "SCARPE OXFORD", "LACE-UP SHOE", "LACE UP SHOE", "DERBY", "MOCCASIN", "MOCASSIN", "MOCASIN", "BOAT SHOE", "BOATSHOE"), "ローファー・オックスフォード", _w("靴・シューズ", "ローファー・オックスフォード"), _m("靴・ブーツ・サンダル", "ドレスシューズ・革靴・ビジネスシューズ")),
    (("BALLET FLAT", "BALLERINA"), "バレエシューズ", _w("靴・シューズ", "バレエシューズ"), None),
    (("FLAT SHOE", "FLATS"), "フラットシューズ", _w("靴・シューズ", "フラットシューズ"), None),
    # "Duffle coat"/"duffel coat" is a garment (toggle-fastened wool coat),
    # not a duffle bag; checked before the generic DUFFLE/DUFFEL bag keyword
    # below so "Hooded Duffle Coat" doesn't misclassify as a bag.
    (("DUFFLE COAT", "DUFFEL COAT"), "コート", _w("アウター", "コート"), _m("アウター・ジャケット", "ピーコート")),
    # Saint Laurent's "LE 5 À 7" bag line is sometimes named without the
    # word "bag" at all (e.g. "Le 5 à 7 Bea in pony hair leather"), so
    # _BAG_KEYWORDS' plain "BAG" match misses it entirely and it falls all
    # the way through to the generic LEATHER rule (confirmed live: this
    # happened, was published, and had to be deleted and redrafted).
    # Checked before LEATHER; source_name.upper() keeps the accent as "À"
    # (Python's str.upper() doesn't strip diacritics), so both the
    # accented and plain-ASCII forms are matched here in case a future
    # source renders it without the accent.
    (("5 À 7", "5 A 7"), "ショルダーバッグ・ポシェット", _w("バッグ・カバン", "ショルダーバッグ・ポシェット"), _m("バッグ・カバン", "バッグ・カバンその他")),
    # Checked before the generic _BAG_KEYWORDS rule below (and before the
    # LEATHER rule further down) so it gets its own dedicated category
    # instead of falling into the shoulder-bag catch-all or, worse, a
    # leather jacket (confirmed live: a "Black Leather and Nylon Backpack"
    # was misclassified as a leather jacket — "BACKPACK" isn't in
    # _BAG_KEYWORDS at all, so it fell all the way through to LEATHER).
    # Same "バックパック・リュック" label on both the men's and women's
    # trees (confirmed live against BUYMA's own category picker).
    (("BACKPACK", "RUCKSACK"), "バックパック・リュック", _w("バッグ・カバン", "バックパック・リュック"), _m("バッグ・カバン", "バックパック・リュック")),
    # "ANAGRAM BASKET" is Loewe's own raffia/straw bag line name (confirmed
    # live against its own product photos: a genuine woven basket-style
    # tote, not footwear despite "Basket" also being French slang for
    # sneaker elsewhere) — checked as this specific brand-line phrase
    # rather than a bare "BASKET", which would risk colliding with an
    # unrelated meaning.
    (("ANAGRAM BASKET",), "かごバッグ", _w("バッグ・カバン", "かごバッグ"), None),
    # "JUMPSUIT" (confirmed live: "Sl Short Jumpsuit" had no other
    # recognized keyword and fell through to the generic LEATHER catch-all).
    # Men's ワンピース・オールインワン tree has no equivalent category at all.
    (("JUMPSUIT",), "オールインワン", _w("ワンピース・オールインワン", "オールインワン・サロペット"), None),
    (_BAG_KEYWORDS, "ショルダーバッグ・ポシェット", _w("バッグ・カバン", "ショルダーバッグ・ポシェット"), _m("バッグ・カバン", "バッグ・カバンその他")),
    # "CARD CASE"/"CREDIT CARD CASE" is the same item as "CARD HOLDER"
    # (confirmed live: "Intrecciato Credit Card Case" had no other
    # recognized keyword and fell through to the generic LEATHER catch-all).
    # "DOCUMENT CASE" is the same item as "CARD HOLDER" (confirmed live:
    # "Small Intrecciato Black Leather Document Case" had no other
    # recognized keyword and fell through to the generic LEATHER catch-all).
    (("CARD HOLDER", "CARDHOLDER", "CARD CASE", "CREDIT CARD CASE", "DOCUMENT CASE"), "カードケース・名刺入れ", _w("財布・小物", "カードケース・名刺入れ"), _m("財布・雑貨", "カードケース・名刺入れ")),
    # Checked before the generic LEATHER rule below, same reasoning as the
    # other small-leather-goods rules above: a "Tablet Holder in Black Grain
    # de Poudre Leather"'s own material text would otherwise false-match as
    # a leather jacket (confirmed live). BUYMA has no dedicated tablet/PC
    # case leaf on either tree (confirmed live against BUYMA's own category
    # picker), so this routes to the closest reviewed match: "ポーチ" (pouch)
    # on the women's tree, since a tablet holder is functionally a padded
    # leather sleeve/pouch; the men's tree has no "ポーチ" leaf at all, so
    # "雑貨・その他" (misc/other) is used there instead.
    (("TABLET HOLDER", "TABLET CASE", "TABLET SLEEVE", "IPAD CASE", "LAPTOP SLEEVE", "LAPTOP CASE"), "ポーチ", _w("財布・小物", "ポーチ"), _m("財布・雑貨", "雑貨・その他")),
    # Also checked before the generic LEATHER rule below: a leather keychain/
    # keyring's own material composition text would otherwise false-match as
    # a leather jacket (confirmed live: a "Double-label keychain in black
    # grained calf leather" was misclassified this way). Women's tree calls
    # this "キーホルダー・キーリング", men's calls it "キーケース・キーリング"
    # (confirmed live against BUYMA's own category picker, same verification
    # approach as the belt/trousers fixes above).
    # "KEY HOLDER"/"KEYHOLDER" added after a "Black Leather Key Holder with
    # Logo" fell through to the generic LEATHER rule (confirmed live): it's
    # the same keychain/keyring product type, just a different name for it.
    (("KEYCHAIN", "KEYRING", "KEY RING", "KEY HOLDER", "KEYHOLDER"), "キーホルダー・キーリング", _w("財布・小物", "キーホルダー・キーリング"), _m("財布・雑貨", "キーケース・キーリング")),
    # "CHARM" (a small bag charm/keyring ornament) — women's 財布・小物 tree
    # has a dedicated バッグチャーム leaf (confirmed live); men's tree has no
    # equivalent, so falls back to the closest catch-all, 雑貨・その他.
    # Moved after the bag-keyword and keychain rules above (was originally
    # checked first): confirmed live a "Small black Rodeo bag ... with
    # charm" (a whole bag whose own hardware includes a charm) was
    # misclassified as a mere bag-charm accessory instead of a bag, and a
    # "Paris charm keychain" lost its more specific キーホルダー・キーリング
    # match to this same over-eager rule.
    (("CHARM",), "バッグチャーム", _w("財布・小物", "バッグチャーム"), _m("財布・雑貨", "雑貨・その他")),
    # Also checked before the generic LEATHER rule below, same reasoning as
    # the keychain rule above: a leather coin purse's own material text
    # would otherwise false-match as a leather jacket (confirmed live: a
    # "Large black leather Cash coin purse" was misclassified this way, and
    # published before being caught). BUYMA calls this "コインケース・小銭
    # 入れ" under the same label on both the women's and men's trees
    # (confirmed live against BUYMA's own category picker).
    (("COIN PURSE", "COIN CASE", "COIN POUCH"), "コインケース・小銭入れ", _w("財布・小物", "コインケース・小銭入れ"), _m("財布・雑貨", "コインケース・小銭入れ")),
    # Checked before the generic LEATHER rule below: a belt's own material
    # composition text ("100% leather") would otherwise false-match as a
    # leather jacket (confirmed live: a "Wide Leather Belt" was misclassified
    # this way).
    # Belt lives under "ファッション雑貨・小物" for both genders, not
    # "アクセサリー" (which is jewelry-only on both the men's and women's
    # trees); confirmed live against BUYMA's own category picker after a
    # men's belt draft failed with "option did not appear" (the earlier
    # "アクセサリー" path had never actually been verified against the
    # men's tree, only assumed to mirror women's).
    (("BELT", "CINTURA"), "ベルト", _w("ファッション雑貨・小物", "ベルト"), _m("ファッション雑貨・小物", "ベルト")),
    # Also checked before the generic LEATHER rule below, same reasoning as
    # BELT above: a pair of leather trousers/shorts/a leather skirt's own
    # material composition text ("Black Leather Trousers") would otherwise
    # false-match as a leather jacket (confirmed live: "Bottega Veneta Black
    # Leather Trousers" was misclassified this way).
    # "BOOTLEG" is a denim leg-cut style, same family as JEANS (confirmed
    # live: "Bootleg" alone, with no other recognized keyword, fell through
    # to the generic LEATHER catch-all).
    # "JEAN" (singular, confirmed live: labelsfashion.com's "Round Fit Jean"
    # had no other recognized keyword and was skipped) matches both "Jean"
    # and "Jeans" via the automatic trailing-S? in the keyword regex.
    (("JEANS", "JEAN", "BOOTLEG"), "デニム・ジーパン", _w("ボトムス", "デニム・ジーパン"), _m("パンツ・ボトムス", "デニム・ジーパン")),
    (("SHORTS",), "ショートパンツ", _w("ボトムス", "ショートパンツ"), _m("パンツ・ボトムス", "ハーフ・ショートパンツ")),
    # "SWEATPANTS"/"SWEAT BOTTOMS" route to men's dedicated スウェットパンツ
    # leaf; women's ボトムス tree has no equivalent (confirmed live), so
    # falls back to the same plain パンツ leaf as the generic rule below.
    (("SWEATPANTS", "SWEAT BOTTOMS"), "パンツ", _w("ボトムス", "パンツ"), _m("パンツ・ボトムス", "スウェットパンツ")),
    # "CARGO PANT"/"CARGO PANTS" route to men's dedicated カーゴパンツ leaf
    # for the same reason.
    (("CARGO PANT", "CARGO PANTS"), "パンツ", _w("ボトムス", "パンツ"), _m("パンツ・ボトムス", "カーゴパンツ")),
    # "PANTALONI" is the Italian plural of "PANTALONE" (already covered
    # below) — labelsfashion.com's own Italian-style naming for Rick Owens
    # pieces uses the plural form (confirmed live: "Pantaloni - Drawstring
    # Long"/"Pantaloni - Tecuatl Track Pant" both fell through to LEATHER).
    # "CAPRI" (capri pants) has no other recognized pants word in some
    # source listings (confirmed live: Balenciaga's "Jackie Capri" was
    # unclassified entirely since it names only the cropped-length style,
    # not "pants"/"trousers").
    (("TROUSER", "PANTS", "PANTALONE", "PANTALONI", "CAPRI"), "パンツ", _w("ボトムス", "パンツ"), _m("パンツ・ボトムス", "パンツ・ボトムスその他")),
    # "MINISKIRT" (fused, no space) doesn't match the bare "SKIRT" word-
    # boundary regex (confirmed live: several "[Color] [Fabric] Miniskirt"
    # names had no other recognized keyword and were skipped entirely).
    (("SKIRT", "GONNA", "MINISKIRT"), "スカート", _w("ボトムス", "スカート"), None),
    # Also checked before the generic LEATHER rule below, same reasoning as
    # the belt/trousers rules above: a "Cassandre Leather Cord Bracelet"'s
    # own material text would otherwise false-match as a leather jacket
    # (confirmed live: two Saint Laurent leather bracelets were misclassified
    # this way). Women's tree calls this "ブレスレット" under "アクセサリー",
    # men's calls it the same "ブレスレット" (a separate "バングル" leaf also
    # exists on the men's tree, but nothing in this rule's keywords implies
    # a bangle specifically) (confirmed live against BUYMA's own category picker).
    (("BRACELET",), "ブレスレット", _w("アクセサリー", "ブレスレット"), _m("アクセサリー", "ブレスレット")),
    # Also checked before the generic LEATHER rule below: a "Continental
    # Wallet in Pebbled Leather"'s own material text would otherwise
    # false-match as a leather jacket (confirmed live: a Saint Laurent
    # continental wallet was misclassified this way). This is simply the
    # existing WALLET rule (previously further down the list, after LEATHER,
    # where it could never actually be reached) moved ahead of it.
    # Checked before the generic WALLET rule below: a "bi-fold"/"tri-fold"
    # wallet folds shut by design and is BUYMA's own "折りたたみ財布"
    # category, not the flat, unfolded "長財布" (long wallet) the generic
    # rule defaults to (confirmed live: multiple "Bi-Fold Wallet"-named
    # products, e.g. a LOEWE "Puzzle bi-fold wallet", had been listed as
    # 長財布 despite folding, since the generic rule has no fold-style
    # awareness at all).
    (("BI-FOLD WALLET", "BIFOLD WALLET", "BI FOLD WALLET", "TRI-FOLD WALLET", "TRIFOLD WALLET", "TRI FOLD WALLET"), "折りたたみ財布", _w("財布・小物", "折りたたみ財布"), _m("財布・雑貨", "折りたたみ財布")),
    (("WALLET", "PORTAFOGLIO"), "長財布", _w("財布・小物", "長財布"), _m("財布・雑貨", "長財布")),
    # Bare "SHOES"/"SHOE" was entirely missing as a catch-all (confirmed
    # live: "Leather Shoes Extreme Low" had no other recognized shoe-type
    # word — no "sneaker"/"loafer"/"boot"/"sandal"/etc. — so it fell all the
    # way through to the generic LEATHER rule below and was misclassified
    # as a leather jacket, repeating the same failure mode already fixed
    # for several specific shoe styles earlier). Checked after every more
    # specific shoe rule above (so a "Lace-Up Shoe" etc. still gets its own
    # more precise category), routed to BUYMA's own generic shoes-catch-all
    # leaf on each gender tree (confirmed live against the category picker).
    (("SHOE",), "シューズ", _w("靴・シューズ", "シューズ・サンダルその他"), _m("靴・ブーツ・サンダル", "靴・ブーツ・サンダルその他")),
    # Moved ahead of the generic LEATHER rule (now near the very end, same
    # place as SCARF below) (must still stay before the SWEATER/MAGLIA/
    # PULLOVER/JUMPER rule further down: some
    # sites name a hooded sweatshirt e.g. "Hoodie Sweater", confirmed live
    # on Stone Island, which would otherwise match the bare "SWEATER"
    # keyword and lose the hood) — confirmed live: a Loewe "Relaxed-Fit
    # Hoodie with Leather Drawstring" was misclassified as a leather jacket
    # because "LEATHER" (describing only the drawstring cord) was checked
    # before this rule ever got a chance to match "Hoodie".
    (("HOODIE", "FELPA CON CAPPUCCIO"), "パーカー", _w("トップス", "パーカー・フーディ"), _m("トップス", "パーカー・フーディ")),
    # Also moved ahead of the generic LEATHER/BIKER rule (now near the very
    # end, same place as SCARF below), same rationale as HOODIE above:
    # confirmed live a Rick Owens "Woven
    # Coat - Sail Biker Coat" in plain polyester (no leather at all) was
    # misclassified as a leather jacket purely because "Biker" was checked
    # before the product's own explicit, repeated "Coat" naming.
    # "TRENCHCOAT" (fused, no space) doesn't match the bare "TRENCH" keyword
    # below due to the trailing (?![A-Za-z]) boundary check (confirmed live:
    # labelsfashion.com's own "Double Breasted Trenchcoat" name fell through
    # entirely to unclassified).
    (("TRENCH", "TRENCHCOAT"), "トレンチコート", _w("アウター", "トレンチコート"), _m("アウター・ジャケット", "トレンチコート")),
    (("CABAN", "COAT", "PARKA"), "コート", _w("アウター", "コート"), _m("アウター・ジャケット", "ピーコート")),
    (("SHEARLING",), "ムートンコート", _w("アウター", "ムートン・ファーコート"), _m("アウター・ジャケット", "アウターその他")),
    (("PIUMINO SMANICATO", "GILET", "PUFFER VEST"), "ダウンベスト", _w("アウター", "ダウンベスト"), _m("アウター・ジャケット", "ダウンベスト")),
    # Bare "VEST" (a plain knit/wool vest, not a down-filled one) is checked
    # after the more specific PUFFER VEST/GILET rule above, so a genuine
    # puffer vest still wins that more specific category (confirmed live:
    # "Wool Knit Vest" had no other recognized keyword and fell through to
    # the generic LEATHER catch-all).
    (("VEST",), "ベスト・ジレ", _w("トップス", "ベスト・ジレ"), _m("トップス", "ベスト・ジレ")),
    # "CREW NECK"/"T-NECK" (bare, no "sweater"/"knit" suffix) are
    # Stone Island's own naming convention for its knit tops (confirmed
    # live: "Crew Neck"/"T-neck" alone had no other recognized keyword and
    # fell through to the generic LEATHER catch-all).
    # "CREWNECK" (fused, no space; confirmed live: labelsfashion.com's
    # "Layered Regular Fit Crewneck" had no other recognized keyword and
    # was skipped) doesn't match the spaced "CREW NECK" word-boundary regex.
    (("CREW NECK", "CREWNECK", "T-NECK"), "ニット・セーター", _w("トップス", "ニット・セーター"), _m("トップス", "ニット・セーター")),
    (("BLOUSON", "BOMBER"), "ブルゾン", _w("アウター", "ブルゾン"), _m("アウター・ジャケット", "ブルゾン")),
    (("DENIM JACKET",), "デニムジャケット", _w("アウター", "ジャケット"), _m("アウター・ジャケット", "デニムジャケット")),
    # "OVERSHIRT"/"OUTERSHIRT" must be checked before the plain SHIRT rule
    # below: both are heavier, jacket-like layers (not a dress shirt), but
    # naive substring matching would otherwise catch "SHIRT" inside them first.
    (("OVERSHIRT", "OUTERSHIRT"), "ジャケット", _w("アウター", "ジャケット"), _m("アウター・ジャケット", "ジャケットその他")),
    # "JKT" is flannels.com's abbreviation for jacket; "BLAZER" is a tailored
    # jacket, listed under the same general jacket category.
    # Checked before the generic JACKET rule below: the men's tree has a
    # dedicated "テーラードジャケット" leaf (confirmed live against BUYMA's
    # own category picker) that the generic rule's "ジャケットその他"
    # catch-all was missing entirely (confirmed live: a "Double-breasted
    # tailored wool twill jacket" fell into ジャケットその他 instead). The
    # women's tree has no equivalent dedicated leaf, so it still routes to
    # the same generic "ジャケット" category as before — only the japanese
    # product-type word (used in the title/description, not tied to the
    # category leaf name) changes to the more precise "テーラードジャケット".
    # Bare "TAILORED" is safe here (not just "TAILORED JACKET" as an exact
    # phrase, since "tailored wool twill jacket" doesn't have them adjacent):
    # every other product type this word shows up on in practice — tailored
    # trousers, a tailored coat, a tailored belt — already matches its own
    # earlier, more specific rule above, so this is only ever reached for
    # genuine jackets (confirmed by checking every "tailored"-named product
    # currently in the local catalog).
    (("BLAZER", "TAILORED", "SPORT COAT"), "テーラードジャケット", _w("アウター", "ジャケット"), _m("アウター・ジャケット", "テーラードジャケット")),
    # "SPORTSJACKET" (fused, no space) doesn't match the bare "JACKET" word-
    # boundary regex (confirmed live: fell through to the generic LEATHER
    # catch-all since the source name had no other recognized keyword).
    # "OUTERWEAR" is a generic synonym with no garment-type word of its own
    # (confirmed live: labelsfashion.com's "Workwear Cocoon Outerwear" had no
    # other recognized keyword in the name, and its own description opens
    # "Jackets with an oversized silhouette..." confirming this is a jacket,
    # not a coat).
    (("GIACCA", "JACKET", "JKT", "SPORTSJACKET", "OUTERWEAR"), "ジャケット", _w("アウター", "ジャケット"), _m("アウター・ジャケット", "ジャケットその他")),
    (("COSTUME INTERO",), "ワンピース水着", _w("水着・ビーチグッズ", "ワンピース水着"), None),
    # "BOXER SWIMMER" (confirmed live: "Knitted Briefs Boxer Swimmer" had no
    # other recognized keyword and fell through to the generic LEATHER
    # catch-all). Women's 水着・ビーチグッズ tree has no equivalent brief-
    # style leaf, so left unmapped there rather than guessing a wrong one.
    (("BOXER SWIMMER",), "水着", None, _m("水着・ビーチグッズ", "水着")),
    (("BIKINI",), "ビキニ", _w("水着・ビーチグッズ", "ビキニ"), None),
    # men_category was None (confirmed live: a men's-target "Baseball Cap"
    # was skipped entirely for lack of a men's rule, even though BUYMA's own
    # category picker has a men's 帽子 > キャップ leaf identical to the
    # women's one).
    (("LOGO CAP", "BASEBALL CAP", "TRUCKER CAP"), "キャップ", _w("帽子", "キャップ"), _m("帽子", "キャップ")),
    # Bare "CAP" (confirmed live: "Signature Green Cotton Cap"/"Ami de Cœur
    # blue cotton denim cap" had no baseball/trucker/logo qualifier and were
    # skipped). Checked after the more specific phrases above only for
    # clarity; routes to the same already-confirmed キャップ leaf either way.
    (("CAP",), "キャップ", _w("帽子", "キャップ"), _m("帽子", "キャップ")),
    (("LOGO HAT",), "ハット", _w("帽子", "ハット"), None),
    # "BEANIE" (confirmed live against BUYMA's category picker: both trees
    # have a dedicated ニットキャップ・ビーニー leaf) — a bare "Beanie" or
    # "Beanie in Cashmere" had no other recognized keyword and fell through
    # to the generic LEATHER catch-all.
    (("BEANIE",), "ニットキャップ・ビーニー", _w("帽子", "ニットキャップ・ビーニー"), _m("帽子", "ニットキャップ・ビーニー")),
    # "BROOCH" — women's アクセサリー tree has a dedicated ブローチ・コサージュ
    # leaf (confirmed live); men's アクセサリー tree has no equivalent, so
    # left unmapped there rather than guessing a wrong men's leaf.
    (("BROOCH",), "ブローチ", _w("アクセサリー", "ブローチ・コサージュ"), None),
    # "SOCKS" — men's ファッション雑貨・小物 tree has a dedicated 靴下・
    # ソックス leaf (confirmed live); women's tree has no equivalent at all,
    # so left unmapped there rather than guessing a wrong leaf.
    (("SOCKS", "CALZINI"), "ソックス", None, _m("ファッション雑貨・小物", "靴下・ソックス")),
    # "BODYSUIT" (confirmed live against BUYMA's category picker: neither
    # tree has a dedicated ボディスーツ leaf — women's インナー・ルームウェア
    # leaves are ルームウェア・パジャマ/ブラジャー/ショーツ/ブラジャー＆ショーツ/
    # スリップ・インナー・キャミ/スパッツ・レギンス/タイツ・ソックス/その他, and
    # women's ワンピース・オールインワン leaves are ワンピース/オールインワン・
    # サロペット/セットアップ/その他; men's インナー・ルームウェア leaves are
    # アンダーシャツ・インナー/トランクス/ブリーフ/ボクサーパンツ/ルームウェア・
    # パジャマ/その他). Maison Margiela's "Nude bodysuit in stretch technical
    # jersey" and "Brown turtleneck bodysuit" are both fitted inner base
    # layers rather than a loose one-piece outer garment, so the インナー・
    # ルームウェアその他 catch-all is the closer fit of the two candidates.
    (("BODYSUIT",), "ボディスーツ", _w("インナー・ルームウェア", "インナー・ルームウェアその他"), _m("インナー・ルームウェア", "インナー・ルームウェアその他")),
    # "LEGGING" (confirmed live: women's インナー・ルームウェア tree has a
    # dedicated スパッツ・レギンス leaf). All leggings candidates seen so far
    # (including Balenciaga's menswear-styled "Black Techwear leggings") are
    # tagged as women's-target products at the source, so the men's path
    # below is an untested fallback to the その他 catch-all, not a confirmed
    # leaf — men's インナー・ルームウェア has no dedicated leggings leaf at all.
    (("LEGGING",), "レギンス", _w("インナー・ルームウェア", "スパッツ・レギンス"), _m("インナー・ルームウェア", "インナー・ルームウェアその他")),
    # "BOXERS" (confirmed live: women's インナー・ルームウェア has a ショーツ
    # leaf, and men's インナー・ルームウェア has a dedicated ボクサーパンツ leaf
    # — Balenciaga's "Striped Cotton Poplin Boxers" was unclassified entirely
    # since the generic SHORT-family rules above don't cover underwear).
    (("BOXERS",), "ボクサーパンツ", _w("インナー・ルームウェア", "ショーツ"), _m("インナー・ルームウェア", "ボクサーパンツ")),
    # "GUANTI" is Italian for gloves (confirmed live: "Guanti In Pelle -
    # Flared Gloves" had no other recognized keyword and fell through to
    # the generic LEATHER catch-all). Category path reused from the
    # already-confirmed LN-CC 手袋 mapping below.
    (("GLOVE", "GUANTI"), "手袋", _w("ファッション雑貨・小物", "手袋"), _m("ファッション雑貨・小物", "手袋")),
    (("MANTELLA", "CAPE", "PONCHO"), "ケープ", _w("アウター", "ポンチョ・ケープ"), None),
    (("EARRING",), "ピアス", _w("アクセサリー", "ピアス"), None),
    (("SUNGLASSES", "OCCHIALI DA SOLE"), "サングラス", _w("アイウェア", "サングラス"), _m("アイウェア", "サングラス")),
    (("BODY",), "トップス", _w("トップス", "トップスその他"), None),
    (("ABITO", "DRESS"), "ワンピース", _w("ワンピース・オールインワン", "ワンピース"), None),
    # "CARDI" is flannels.com's abbreviation for cardigan.
    (("CARDIGAN", "CARDI"), "カーディガン", _w("トップス", "カーディガン"), _m("トップス", "カーディガン")),
    # "JUMPER" is British English for a knit sweater.
    (("MAGLIA", "SWEATER", "PULLOVER", "JUMPER"), "ニット・セーター", _w("トップス", "ニット・セーター"), _m("トップス", "ニット・セーター")),
    (("POLO",), "ポロシャツ", _w("トップス", "ポロシャツ"), _m("トップス", "ポロシャツ")),
    (("FELPA", "SWEATSHIRT"), "スウェット", _w("トップス", "スウェット・トレーナー"), _m("トップス", "スウェット・トレーナー")),
    (("T-SHIRT",), "Tシャツ", _w("トップス", "Tシャツ・カットソー"), _m("トップス", "Tシャツ・カットソー")),
    # "BLOUSE" is the English equivalent of "BLUSA" (confirmed live: several
    # "[Color] blouse with [detail]" names had no other recognized keyword
    # and were skipped despite BLUSA already being covered).
    (("CAMICIA", "CAMICETTA", "BLUSA", "BLOUSE", "SHIRT"), "シャツ", _w("トップス", "ブラウス・シャツ"), _m("トップス", "シャツ")),
    # Checked before the generic TOP rule below, which would otherwise match
    # "tank top" on its "TOP" substring alone and misclassify it into the
    # トップスその他 catch-all instead of BUYMA's own dedicated タンクトップ
    # subcategory (confirmed live against BUYMA's own category picker: same
    # label "タンクトップ" on both the women's and men's trees).
    (("TANK TOP", "TANK"), "タンクトップ", _w("トップス", "タンクトップ"), _m("トップス", "タンクトップ")),
    (("TOP",), "トップス", _w("トップス", "トップスその他"), _m("トップス", "トップスその他")),
    # "LEATHER"/"PELLE"/"BIKER" describing the MATERIAL (not phrased as its
    # own "leather jacket"/"biker jacket" - those already match the JACKET
    # rule above on the word "jacket" itself) is a paired material/style
    # detail on an otherwise ordinary garment, not the product itself -
    # same rationale as SCARF below. Originally checked right after
    # TRENCH/CABAN/COAT/PARKA, which meant ANY product merely mentioning
    # leather anywhere in its name - a shirt, a vest, an overshirt, gloves,
    # boots, a document case - lost its own correct, far more specific
    # category to this one purely because it ran first (confirmed live on
    # "White leather shirt", "Brown faux leather zip-up vest", "Black
    # leather overshirt", "Guanti In Pelle - Flared Gloves", "Stivali In
    # Pelle - Sneakwaders", "Small Intrecciato black leather document
    # case" - all silently became レザージャケット). A genuine leather
    # jacket/coat with no other specific keyword still falls through all
    # the way here and gets this category, same as before.
    (("BIKER", "PELLE", "LEATHER"), "レザージャケット", _w("アウター", "レザージャケット・コート"), _m("アウター・ジャケット", "レザージャケット")),
    # "SCARF" — women's ファッション雑貨・小物 tree has a dedicated スカーフ
    # leaf; men's tree has no separate "scarf" (only マフラー/ストール, which
    # are already their own distinct accessory types), so men falls back to
    # the closest equivalent, マフラー, rather than being left unclassified.
    # Moved to the very end, after every specific garment-type rule above
    # (was originally checked much earlier): confirmed live multiple
    # "[Sweater/Shirt/Dress/T-shirt] with scarf"-style names — where the
    # scarf is a paired accessory detail on an otherwise ordinary garment,
    # not the product itself — were losing their correct, more specific
    # garment category to this rule purely because it ran first.
    (("SCARF", "SCIARPA"), "スカーフ", _w("ファッション雑貨・小物", "スカーフ"), _m("ファッション雑貨・小物", "マフラー")),
)

_EASY_BUYMA_PACKET = ("かんたんBUYMA便【匿名配送】 - ゆうパケット", 300)
_EASY_BUYMA_60 = ("かんたんBUYMA便【匿名配送】 - ゆうパック 60サイズ", 800)
_EASY_BUYMA_80 = ("かんたんBUYMA便【匿名配送】 - ゆうパック 80サイズ", 950)
_EASY_BUYMA_100 = ("かんたんBUYMA便【匿名配送】 - ゆうパック 100サイズ", 1100)

# Multiple methods are checked on the form so the actual shipment can match
# the real parcel size. The first entry defines buyer_shipping_jpy.
_DEFAULT_SHIPPING_METHODS = (_EASY_BUYMA_PACKET, _EASY_BUYMA_60)

# Pants/jeans sizes are often given as a raw waist measurement (e.g. "24",
# "25") rather than an IT dress size, which BUYMA's reference-size dropdown
# has no direct equivalent for; this standard chart is appended to the size
# notes so buyers can self-convert instead of seeing no guidance at all.
_WAIST_SIZED_PRODUCT_TYPES = {"デニム・ジーパン", "パンツ", "ショートパンツ"}
# Product types with no real clothing-size concept; see the size_variation
# override in listing_settings_for_candidate().
# Accessory types with no real clothing/shoe size concept. flannels.com
# reuses its size-selector DOM slot for per-colorway swatch codes on these
# pages (confirmed for both sunglasses and bags), which would otherwise be
# mistaken for real sizes.
_NO_SIZE_PRODUCT_TYPES = {"サングラス", "ショルダーバッグ・ポシェット", "長財布", "ベルト", "カードケース・名刺入れ"}
_WAIST_SIZE_REFERENCE_TABLE = (
    "■海外パンツサイズ目安（ウエスト表記の場合）\n"
    "XXS：22-23 / XS：24-25 / S：26-27 / M：28-29 / "
    "L：30-31 / XL：32-33 / XXL：34-35 / XXXL：36-37"
)
_COLOR_RULES = (
    # "BLK" is flannels.com's abbreviation for black.
    (("NERO", "BLACK", "NOIR", "BLK"), ("ブラック", "ブラック")),
    # "EGGSHELL" is a pale off-white; "BLANC" is French for white; "WHT" is
    # flannels.com's abbreviation. Safe to include now that classify_color()
    # picks the earliest-occurring color word rather than the first matching
    # rule.
    # "CHALKY" is a pale, chalk-like off-white (confirmed against product photos).
    # "ALABASTER" is a pale white stone tone (confirmed against product photos).
    # "CHALK" (bare, without the "-Y") is labelsfashion.com's own colorway
    # name for a Bottega Veneta tee (confirmed against product photo).
    # "CREAM WHITE" is a compound phrase naming an off-white shade, not a
    # separate tan/beige hue (confirmed live: AMI Paris's own stated color
    # "Cream white/Charcoal grey" for a striped polo was earliest-matched by
    # the bare "CREAM" keyword in the BEIGE group below, misclassifying a
    # grey/off-white striped item as ベージュ). Must be listed here, ahead of
    # bare "CREAM", so the compound phrase's identical start index wins via
    # classify_color()'s first-rule-at-that-index tie-break.
    (("BIANCO", "WHITE", "OFF-WHITE", "OFFWHITE", "AVORIO", "IVORY", "PANNA", "EGGSHELL", "BLANC", "WHT", "CHALKY", "ALABASTER", "CHALK", "CREAM WHITE"), ("ホワイト", "ホワイト")),
    # "AVION" and "GRIS" (French for grey), and "CHARCOAL"/"SALT & PEPPER"
    # (mixed black-and-white flecked wool) are used by flannels.com brands.
    # "PEARL" is Rick Owens' signature pale dove-grey colorway name (confirmed
    # against product photos) — note this can also appear as a literal
    # material word ("pearl earrings"), a rare false-positive accepted here
    # since the colorway usage is far more common in this dataset. "MINERAL"
    # and "TUFO" (Italian for volcanic tuff stone) are both stone-grey tones
    # used by Bottega Veneta.
    # "CEMENT" is a grey tone used by Fear of God (confirmed against product swatches).
    # "BASALT" is a dark volcanic-stone grey colorway name (e.g. Bottega
    # Veneta "Orbit Zesty / Basalt sneakers").
    (("GRIGIO", "GREY", "GRAY", "ANTRACITE", "ANTHRACITE", "AVION", "GRIS", "CHARCOAL", "SALT & PEPPER", "SALT AND PEPPER", "PEARL", "MINERAL", "TUFO", "CEMENT", "BASALT"), ("グレー", "グレー")),
    # "CREME" is the French spelling, used by flannels.com brands.
    # "GINGER" (as in "Ginger/Ash") reads as a light tan, confirmed against
    # product photos.
    # "NATURALE" is Italian for "natural" (undyed fabric), used by Prada
    # descriptions for an off-white/ecru tone; "NATURAL" is the English
    # spelling (confirmed live: a Loewe "Anagram Basket" raffia bag listed
    # as "Natural/Tan" is a cream/natural-raffia body with only the leather
    # handles in tan — "NATURAL" must outrank "TAN" via earliest-position-wins,
    # which requires it be in _COLOR_RULES's vocabulary at all).
    # "SAND"/"SAHARA"/"TRAVERTINE" are all warm sandy-tan tones; "GREIGE" is
    # a grey-beige blend; "MERINGUE" is Bottega Veneta's pale cream colorway
    # name; "VANILLA" is a pale creamy tone (all confirmed against product
    # photos/swatches).
    # "CREAM" is the English spelling ("CREMA"/"CREME" above already cover
    # the Italian/French forms).
    # "SEA SALT" is a pale off-white leather colorway name.
    # "DUNE" is a sandy-tan Balenciaga colorway name (confirmed against
    # product photo).
    (("BEIGE", "SABBIA", "CREMA", "CREME", "TAUPE", "ECRU", "GINGER", "NATURALE", "NATURAL", "SAND", "SAHARA", "TRAVERTINE", "GREIGE", "MERINGUE", "VANILLA", "CREAM", "SEA SALT", "DUNE"), ("ベージュ", "ベージュ")),
    # "CAMEL"/"CAMMELLO" get their own color_name ("キャメル") rather than the
    # plain "ベージュ" the rest of this group uses, same rationale as
    # KHAKI/BREEN below: BUYMA's color_family dropdown has no dedicated
    # camel option, but color_name is free text (confirmed live: a
    # Balenciaga "Carrie" bag in a saturated tan suede, distinctly more
    # golden-brown than a pale beige, read oddly as just "ベージュ").
    (("CAMMELLO", "CAMEL"), ("ベージュ", "キャメル")),
    # "DUST" is Rick Owens' signature dark taupe-brown color (confirmed
    # against product photos, not a beige tone despite the name); "NOISETTE"
    # is French for hazelnut/brown. "CACAO" (cocoa) and "TURKISH COFFEE" are
    # both dark-brown colorway names (confirmed against product swatches).
    # "MAHOGANY" (reddish wood-brown), "ESPRESSO" (dark coffee brown), "MUD",
    # "AMBER" (Bottega Veneta's honey-brown suede colorway), "FONDENTE"
    # (Italian for "dark chocolate"/melting) and "FONDANT" (Bottega Veneta's
    # own colorway name — despite the usually-white dessert icing, confirmed
    # against product photos to be a dark chocolate-brown, not pink as
    # first assumed), "TANNIN" (tea/wine brown), "HAVANA" (tortoiseshell
    # brown), "CARAMEL", and the English spelling "CHOCOLATE" (Italian
    # "CIOCCOLATO" was already covered) are all brown tones confirmed
    # against product photos/swatches.
    # "OAK" is a light wood-brown tone; "PECAN" and "TOFFEE" are nut/candy
    # brown tones; "BURNT" alone (e.g. a bare "Color: Burnt", confirmed live
    # on a product whose own name spelled it out as "burnt brown") is
    # treated as brown by default since it's otherwise ambiguous on its own.
    # "SQUIRREL" is a light-brown fur/leather colorway name used by Loewe
    # (confirmed against product photos — the product's own name in both
    # cases spelled it out as "light brown").
    # "MOCHA" is a coffee-brown tone (confirmed live: a "Mocha Brown Tabi
    # Ankle Boots" had a stale pre-existing ホワイト value from before this
    # word was recognized at all).
    # "CHESTNUT"/"DARK CHESTNUT" is a dark reddish-brown leather colorway
    # name used by Loewe (confirmed against product photo).
    # "TAN" was previously grouped under ベージュ ("light tanned-leather
    # brown"), but a live product photo (Balenciaga "Bel Air Carry All Mini"
    # in "Tan Cowboy") showed a saturated cognac/caramel leather tone, not a
    # pale beige — moved here alongside "COGNAC"/"CARAMEL".
    # "HAZELNUT" (a warm mid-brown, confirmed against product photos of AMI
    # PARIS trousers/jackets described this way) and "WALNUT" (a dark
    # brown wood tone, e.g. Balenciaga "dark walnut leather") are both
    # unambiguous brown tones.
    # "NOIX" is French for "walnut/nut" (e.g. thedoublef.com's own
    # authoritative "Color: Dark Noix" field on a Balenciaga bag).
    (("MARRONE", "BROWN", "CIOCCOLATO", "MORO", "CUOIO", "TABACCO", "COGNAC", "DUST", "NOISETTE", "CACAO", "TURKISH COFFEE", "MAHOGANY", "ESPRESSO", "MUD", "AMBER", "FONDENTE", "FONDANT", "TANNIN", "HAVANA", "CARAMEL", "CHOCOLATE", "OAK", "PECAN", "TOFFEE", "BURNT", "SQUIRREL", "MOCHA", "CHESTNUT", "TAN", "HAZELNUT", "WALNUT", "NOIX"), ("ブラウン", "ブラウン")),
    # "ENCRE" is French for ink, a very dark navy/blue-black. "ABYSS" is a
    # Bottega Veneta colorway name for the same deep near-black navy
    # (confirmed live: left unrecognized entirely, it stayed as literal
    # garbage text in a generated title — "BOTTEGA VENETA グレー /Abyss/
    # Scarlet checked シャツ" — since _model_descriptor() only strips color
    # words it actually recognizes).
    (("NAVY", "BLU SCURO", "INDACO", "INDIGO", "ENCRE", "ABYSS"), ("ネイビー", "ネイビー")),
    # "DENIM" deliberately excluded: it names a fabric, not a color, and a
    # product's name/description mentioning it (e.g. "Denim Jacket") doesn't
    # mean the item's actual color is blue (confirmed live: black and white
    # denim pieces were being misclassified as blue this way).
    # "BLEU" is French for blue. "PACIFIC" is a mid-blue colorway name used
    # by Bottega Veneta (confirmed against product swatches). "WASHED
    # DENIM"/"MEDIUM WASH" are kept as full multi-word phrases rather than
    # the bare "DENIM"/"WASH": unlike a garment merely made of denim fabric
    # (deliberately excluded below), these are the product's own explicit
    # "Color: Washed Denim"/"Color: Medium Wash" values, so the false-
    # positive concern that ruled out bare "DENIM" doesn't apply here.
    (("BLU", "BLUE", "BLEU", "COBALTO", "AZZURRO", "CELESTE", "PACIFIC", "WASHED DENIM", "MEDIUM WASH"), ("ブルー", "ブルー")),
    # "LODEN" is a traditional dark olive-green wool color; "SAUGE" is French
    # for sage. "OLIVE"/"SAGE" (English spellings; the Italian equivalents
    # "OLIVA"/"SALVIA" were already covered), "PICKLE" (a dark olive-green
    # Bottega Veneta colorway), "WILLOW" (a muted grey-green), and "LIME"
    # (yellow-green) are all confirmed against product photos/swatches.
    # "CHARTREUSE" is a yellow-green tone.
    # "KHAKI"/"KAKI" and "BREEN" get their own color_name ("カーキ"/"ブリーン")
    # rather than the plain "グリーン" the rest of this group uses: BUYMA's
    # color_family dropdown only offers the broad "グリーン（緑）系" bucket
    # (no separate khaki/breen option), but color_name itself is free text,
    # so these items can still say the more specific shade name rather than
    # a generic "グリーン" (confirmed live: a "Khaki Green Double-Breasted
    # Wool Jacket" read oddly as just "グリーン" in the generated title, and
    # a "Breen" colorway item had the same issue).
    (("KHAKI", "KAKI"), ("グリーン", "カーキ")),
    (("BREEN",), ("グリーン", "ブリーン")),
    # "EVERGREEN" is a dark-green Loewe leather colorway name (confirmed
    # against product photo).
    (("VERDE", "GREEN", "MILITARE", "OLIVA", "SALVIA", "LODEN", "SAUGE", "OLIVE", "SAGE", "PICKLE", "WILLOW", "LIME", "CHARTREUSE", "EVERGREEN"), ("グリーン", "グリーン")),
    # "WINETASTING" is a dark wine/burgundy colorway name (confirmed against
    # product swatches). "BAROLO" (named after the Italian red wine) is
    # Bottega Veneta's own deep wine-red colorway name.
    # "SCARLET" is a standard bright-red color name (confirmed live: left
    # unrecognized, it stayed as literal garbage text in a generated title
    # alongside the "ABYSS" case above, from the same "Pearl/Abyss/Scarlet
    # checked shirt" source name).
    # "MERLOT" is a dark wine-red leather colorway name (e.g. Balenciaga "Le
    # City pouch in Merlot leather"), same family as BORDEAUX/BAROLO above.
    # "RUBY" is a bright gem-red colorway name (e.g. thedoublef.com's own
    # authoritative "Color: Ruby" field on a Balenciaga bag whose own
    # product name separately said "Burgundy" — the two are close enough
    # in the same red family that this doesn't change color_family).
    (("ROSSO", "RED", "BORDEAUX", "BURGUNDY", "VINACCIA", "WINETASTING", "BAROLO", "SCARLET", "MERLOT", "RUBY"), ("レッド", "レッド")),
    # "BLUSH" is a pale dusty-pink leather colorway name (e.g. Balenciaga
    # "Le City medium handbag in Blush leather").
    (("ROSA", "PINK", "FUCSIA", "MAGENTA", "ROSE", "BLUSH"), ("ピンク", "ピンク")),
    (("VIOLA", "PURPLE", "VIOLET", "LILLA", "LAVANDA"), ("パープル", "パープル")),
    # "JAUNE" is French for yellow (e.g. thedoublef.com's own authoritative
    # "Color: Jaune Pastel" field on an AMI PARIS skirt).
    (("GIALLO", "YELLOW", "SENAPE", "MOSTARDA", "JAUNE"), ("イエロー", "イエロー")),
    # "MANDARIN" is mandarin-orange (confirmed against an explicit "Color:
    # Mandarin" field on two products; a third product's name uses
    # "Mandarin" as a collar style instead, but that item has its own
    # separate authoritative Color: value, so this keyword never gets
    # reached for it).
    (("ARANCIONE", "ORANGE", "CORALLO", "MANDARIN"), ("オレンジ", "オレンジ")),
    (("ARGENTO", "SILVER"), ("シルバー", "シルバー")),
    # "BRASS" is a gold/bronze metal-finish tone.
    (("ORO", "GOLD", "DORATO", "BRASS"), ("ゴールド", "ゴールド")),
    # BUYMA's own color-family dropdown includes a dedicated
    # "クリア（透明）系" (clear/transparent) option (confirmed live against the
    # category picker) that nothing in this table mapped to yet.
    (("TRANSPARENT", "CLEAR", "TRASPARENTE"), ("クリア", "クリア")),
    # "MULTICOLORED"/"MULTICOLOURED" (with the "-ED" adjective suffix) don't
    # match the bare "MULTICOLOR"/"MULTICOLOUR" keywords below: the matching
    # regex's trailing "(?![A-Z])" check (needed elsewhere to allow a color
    # keyword glued directly to a numeric colorway code, e.g. "Black1000")
    # also blocks a following letter, rejecting "-ED" (confirmed live: a
    # "Multicolored striped cotton sweater" fell through to no match at all).
    # "CHECKERED"/"CHECKED"/"PLAID"/"TARTAN"/"HOUNDSTOOTH"/"GINGHAM" are all
    # multi-color check/pattern styles, not a single solid hue — treated as
    # マルチカラー rather than picking one arbitrary color out of the
    # pattern (confirmed live: a "Double-breasted checkered jacket" with a
    # "pollen/brown/navy check pattern" had been listed as a plain ブラウン,
    # which undersold how visually multicolored the actual check weave is).
    # Bare "PRINT" was deliberately removed from this list (confirmed live:
    # it matched ordinary "logo print"/"back logo print" phrasing on plain
    # solid-color items — a Stone Island black tee and a Jil Sander black
    # coat both had nothing multicolored about them at all — since English
    # descriptions use "print" for a printed graphic far more often than for
    # an actual pattern fabric). "STAMPA"/"FANTASIA" (Italian) and
    # "FLOREALE" (floral) still cover genuine print/pattern fabric mentions.
    # "LEOPARD" and "TAPESTRY" are named here specifically instead (bare,
    # not requiring an adjacent "PRINT"): removing bare "PRINT" briefly
    # regressed a "Leopard print short dress" and a "Wanderlust Billow
    # dress with tapestry print" back to a single incidental color
    # (confirmed live) — both words are themselves unambiguous multi-color
    # pattern names regardless of whether "print" happens to sit next to them.
    # "MULTITONE" (e.g. a Loewe "Tan Multitone" colorway on a shearling
    # sneaker mixing light beige, dark brown, and cream in one shoe,
    # confirmed against product photo) explicitly signals the item isn't a
    # single hue, same as the pattern-fabric words above.
    (("MULTICOLOR", "MULTICOLORED", "MULTICOLOUR", "MULTICOLOURED", "MULTITONE", "FANTASIA", "STAMPA", "FLOREALE", "CHECKERED", "CHECKED", "PLAID", "TARTAN", "HOUNDSTOOTH", "GINGHAM", "LEOPARD", "TAPESTRY"), ("マルチカラー", "マルチカラー")),
)

# Pattern-fabric keywords override classify_color()'s normal
# earliest-position-wins pick, regardless of where they sit in the text
# (confirmed live: "Pearl/Abyss/Scarlet checked shirt" — three individual
# color names listed ahead of "checked" — picked "Pearl" as the earliest
# match and returned plain グレー, missing that the source name is
# describing a multi-color check pattern, not a solid pearl-grey shirt).
# A pattern fabric is categorically different information from a single
# hue, so its presence anywhere in the text wins outright.
_PATTERN_FABRIC_KEYWORDS = frozenset(
    {"CHECKERED", "CHECKED", "PLAID", "TARTAN", "HOUNDSTOOTH", "GINGHAM", "LEOPARD", "TAPESTRY", "MULTITONE"}
)

# Small, light items ship in a envelope-style packet; bags, shoes, and
# outerwear are bulkier, so all three box sizes are offered and BUYMA (or
# the seller at fulfillment time) picks whichever actually fits.
_SHIPPING_60_80_100 = (_EASY_BUYMA_60, _EASY_BUYMA_80, _EASY_BUYMA_100)
_SHOE_PRODUCT_TYPES = (
    "パンプス", "サンダル・ミュール", "スニーカー", "スリッポン", "レインブーツ",
    "ショートブーツ・ブーティ", "ロングブーツ", "ブーツ",
    "ローファー・オックスフォード", "バレエシューズ", "フラットシューズ",
)
_BAG_PRODUCT_TYPES = ("ショルダーバッグ・ポシェット", "カードケース・名刺入れ")
_OUTER_PRODUCT_TYPES = (
    "レザージャケット", "ムートンコート", "トレンチコート", "コート",
    "ブルゾン", "デニムジャケット", "ジャケット",
)
_SHIPPING_METHODS_BY_PRODUCT_TYPE = {
    "Tシャツ": (_EASY_BUYMA_PACKET,),
    **{name: _SHIPPING_60_80_100 for name in (*_SHOE_PRODUCT_TYPES, *_BAG_PRODUCT_TYPES, *_OUTER_PRODUCT_TYPES)},
    "ワンピース": (_EASY_BUYMA_60, _EASY_BUYMA_80),
}


def load_approved_candidate_rows(path: Path, *, approve_all: bool) -> list[dict[str, str]]:
    try:
        with path.open(newline="", encoding="utf-8-sig") as input_file:
            rows = list(csv.DictReader(input_file))
    except OSError as error:
        raise CandidatePreparationError(f"Cannot read candidate CSV: {path}") from error
    if not rows:
        raise CandidatePreparationError(f"Candidate CSV contains no products: {path}")
    approved = rows if approve_all else [row for row in rows if row.get("approved", "").strip().casefold() in {"yes", "true", "1", "y"}]
    if not approved:
        raise CandidatePreparationError("No approved candidates; mark approved=yes or pass --approve-all")
    return approved


def load_description_translations(path: Path) -> dict[str, str]:
    """Load SKU -> hand-translated Japanese product-detail text, if the file exists."""
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise CandidatePreparationError(f"Cannot read description translations: {path}") from error
    if not isinstance(payload, dict):
        raise CandidatePreparationError(f"Description translations must be a SKU -> text object: {path}")
    return {str(sku): str(text) for sku, text in payload.items()}


def load_color_overrides(path: Path) -> dict[str, tuple[str, str]]:
    """Load SKU -> (color_family, color_name) manual overrides, if the file exists."""
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise CandidatePreparationError(f"Cannot read color overrides: {path}") from error
    if not isinstance(payload, dict):
        raise CandidatePreparationError(f"Color overrides must be a SKU -> [family, name] object: {path}")
    overrides: dict[str, tuple[str, str]] = {}
    for sku, value in payload.items():
        if not isinstance(value, list) or len(value) != 2:
            raise CandidatePreparationError(f"Color override for {sku} must be [color_family, color_name]: {path}")
        overrides[str(sku)] = (str(value[0]), str(value[1]))
    return overrides


def load_target_overrides(path: Path) -> dict[str, str]:
    """Load SKU -> "men"/"women" manual gender overrides, if the file exists."""
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise CandidatePreparationError(f"Cannot read target overrides: {path}") from error
    if not isinstance(payload, dict):
        raise CandidatePreparationError(f"Target overrides must be a SKU -> \"men\"/\"women\" object: {path}")
    overrides: dict[str, str] = {}
    for sku, value in payload.items():
        normalized = str(value).strip().casefold()
        if normalized not in {"men", "women"}:
            raise CandidatePreparationError(f"Target override for {sku} must be \"men\" or \"women\": {path}")
        overrides[str(sku)] = normalized
    return overrides


def load_category_overrides(path: Path) -> dict[str, tuple[str, tuple[str, ...]]]:
    """Load SKU -> (product_type, category_path) manual overrides, if the file exists.

    For source names labelsfashion.com's own JSON-LD "name" field is too
    generic to classify at all (e.g. "Slim Cargo Geth" — confirmed live: the
    page's own <title> tag says "Rick Owens Cargo Pants - Slim Cargo Geth",
    a fuller name the JSON-LD never carries), or where the product itself
    turned out to be something else entirely (e.g. a "Nano Speedy Dating
    Monogram" bag whose <title> tag was actually "Maison Margiela Balaclava
    - Ribbed Wool Design" — a labelsfashion.com data-integrity issue, not a
    classification gap). Same override pattern as load_color_overrides()/
    load_target_overrides() above.
    """
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise CandidatePreparationError(f"Cannot read category overrides: {path}") from error
    if not isinstance(payload, dict):
        raise CandidatePreparationError(f"Category overrides must be a SKU -> [product_type, [category, ...]] object: {path}")
    overrides: dict[str, tuple[str, tuple[str, ...]]] = {}
    for sku, value in payload.items():
        if not isinstance(value, list) or len(value) != 2 or not isinstance(value[1], list):
            raise CandidatePreparationError(
                f"Category override for {sku} must be [product_type, [category, ...]]: {path}"
            )
        overrides[str(sku)] = (str(value[0]), tuple(str(part) for part in value[1]))
    return overrides


def prepare_candidate_packages(
    products: list[Product],
    candidate_rows: list[dict[str, str]],
    base_settings: ListingSettings,
    output_root: Path,
    *,
    download_images: bool = True,
    description_translations: dict[str, str] | None = None,
    color_overrides: dict[str, tuple[str, str]] | None = None,
    target_overrides: dict[str, str] | None = None,
    category_overrides: dict[str, tuple[str, tuple[str, ...]]] | None = None,
) -> list[Path]:
    by_identity = {(product.product_url.strip(), product.sku.strip().casefold()): product for product in products}
    translations = description_translations or {}
    colors = color_overrides or {}
    targets = target_overrides or {}
    categories = category_overrides or {}
    folders: list[Path] = []
    skipped: list[tuple[str, str]] = []
    for row in candidate_rows:
        key = (row.get("product_url", "").strip(), row.get("sku", "").strip().casefold())
        product = by_identity.get(key)
        if product is None:
            raise CandidatePreparationError(f"Candidate was not found in product CSV: {row.get('sku', '')}")
        try:
            settings = listing_settings_for_candidate(
                product,
                row,
                base_settings,
                translated_details=translations.get(product.sku),
                color_override=colors.get(product.sku),
                target_override=targets.get(product.sku),
                category_override=categories.get(product.sku),
            )
        except CandidatePreparationError as error:
            skipped.append((product.sku, str(error)))
            continue
        folders.append(prepare_listing_package(product, settings, output_root, download_images=download_images))
    if skipped:
        import logging

        for sku, reason in skipped:
            logging.warning("Skipped candidate %s: %s", sku, reason)
        logging.warning(
            "Skipped %d of %d candidates; handle them manually or extend the rules.",
            len(skipped),
            len(candidate_rows),
        )
    if not folders:
        raise CandidatePreparationError("Every candidate was skipped; nothing to prepare.")
    return folders


# BUYMA's "買付地" (purchasing location) fields must match the actual
# storefront the item was bought from, not a single hardcoded default —
# eleonora/antonia are Italian sites, flannels.com is British.
_BUYING_LOCATION_BY_SHOP = {
    "eleonora": ("ヨーロッパ", "イタリア"),
    "antonia": ("ヨーロッパ", "イタリア"),
    "flannels": ("ヨーロッパ", "イギリス"),
    # labelsfashion.com's checkout country selector defaults to "Nederland"
    # (confirmed live), unlike thedoublef.com/eleonora/antonia which are
    # Italy-based and share the default via `base`.
    "labelsfashion": ("ヨーロッパ", "オランダ"),
    "lncc": ("ヨーロッパ", "イギリス"),
}


def listing_settings_for_candidate(
    product: Product,
    candidate: dict[str, str],
    base: ListingSettings,
    *,
    translated_details: str | None = None,
    color_override: tuple[str, str] | None = None,
    target_override: str | None = None,
    category_override: tuple[str, tuple[str, ...]] | None = None,
) -> ListingSettings:
    effective_target = target_override or _default_target(product)
    if category_override is not None:
        product_type, category_path = category_override
    elif product.shop_code == "lncc":
        product_type, category_path = classify_lncc_product(
            product.product_url, product.name, effective_target, description=product.description
        )
    else:
        product_type, category_path = classify_product(product.name, effective_target, description=product.description)
    if color_override is not None:
        color_family, color_name = color_override
    else:
        try:
            if product.shop_code == "lncc":
                color_family, color_name = classify_lncc_color(product.color, product.name, product.description)
            else:
                color_family, color_name = classify_color(product)
        except CandidatePreparationError:
            import logging

            logging.warning(
                "No color rule matched %s; using 色指定なし (set the color manually if BUYMA requires one)",
                product.sku,
            )
            color_family, color_name = "色指定なし", ""
    listing_price = _positive_int(candidate, "suggested_listing_price_jpy")
    expected_profit = _positive_int(candidate, "expected_profit_jpy")
    expected_margin = _decimal(candidate, "expected_profit_margin")
    if product.shop_code == "lncc":
        title = _lncc_title(product.brand, product_type, product.name, color_name)
    else:
        title = _title(product.brand, product_type, product.name, color_name)
    description = _description(product, product_type, translated_details=translated_details)
    shipping_options = _SHIPPING_METHODS_BY_PRODUCT_TYPE.get(product_type, _DEFAULT_SHIPPING_METHODS)
    shipping_method, buyer_shipping = shipping_options[0]
    shipping_methods = [option[0] for option in shipping_options]
    source_price = product.current_price
    private_memo = (
        f"仕入先: {product.shop_name}\n"
        f"仕入先URL: {product.product_url}\n"
        f"仕入価格: {product.currency} {format(source_price, 'f') if source_price is not None else '不明'}\n"
        f"想定利益: {expected_profit}円\n"
        f"想定利益率: {format(expected_margin, '.2%')}"
    )
    size_notes = (
        "現地の正規取扱店で在庫を確認できたサイズのみ掲載しております。"
        "人気サイズは早期に売り切れる場合がございますので、"
        "ご注文前に必ず在庫確認をお願いいたします。"
    )
    if product_type in _WAIST_SIZED_PRODUCT_TYPES:
        size_notes = f"{size_notes}\n\n{_WAIST_SIZE_REFERENCE_TABLE}"
    # Eyewear has no real clothing sizes; flannels.com's "size" swatch slot
    # is reused for colorway codes on some sunglasses listings (confirmed
    # live: scraped "sizes" like "75733403" are actually per-color SKUs),
    # so force no size variation rather than showing those as fake sizes.
    size_variation = product_type not in _NO_SIZE_PRODUCT_TYPES and not _is_single_free_size(product.sizes)
    buying_region, buying_country = _BUYING_LOCATION_BY_SHOP.get(
        product.shop_code, (base.buying_region, base.buying_country)
    )
    return replace(
        base,
        japanese_title=title,
        japanese_description=description,
        buyma_category_path=list(category_path),
        color_family=color_family,
        color_name=color_name,
        listing_price_jpy=listing_price,
        buyer_shipping_jpy=buyer_shipping,
        shipping_method=shipping_method,
        shipping_methods=shipping_methods,
        private_memo=private_memo,
        size_notes=size_notes,
        size_unit="指定なし",
        size_variation=size_variation,
        description_source_url=product.product_url,
        buying_region=buying_region,
        buying_country=buying_country,
    )


def _is_single_free_size(sizes: list[object]) -> bool:
    if len(sizes) != 1:
        return False
    size_text = str(getattr(sizes[0], "size", "")).strip().casefold()
    return size_text in {"one size", "onesize", "free", "free size", "freesize", "os"}


def _default_target(product: Product) -> str:
    # Bags sell better listed as women's on BUYMA regardless of which
    # gendered source collection they were scraped from; everything else
    # (shoes, clothing, ...) follows the supplier's own classification.
    normalized = " ".join(product.name.upper().split())
    if any(keyword in normalized for keyword in _BAG_KEYWORDS):
        return "women"
    return product.target


def classify_product(
    source_name: str, target: str = "women", *, description: str = ""
) -> tuple[str, tuple[str, ...]]:
    normalized = " ".join(source_name.upper().split())
    is_men = target.strip().casefold() == "men"
    # "SMALL"/"COMPACT" and "WALLET" don't have to sit adjacent in the
    # source name (e.g. "Explorer small black wallet" — confirmed live: a
    # compact, square snap-closure wallet had been listed as 長財布/long
    # wallet since the generic WALLET rule below has no size awareness), so
    # this is checked as two independent word matches rather than one
    # _PRODUCT_RULES keyword phrase.
    if re.search(r"\bWALLETS?\b", normalized) and re.search(r"\b(SMALL|COMPACT)\b", normalized):
        target_path = _m("財布・雑貨", "折りたたみ財布") if is_men else _w("財布・小物", "折りたたみ財布")
        return "折りたたみ財布", target_path
    # labelsfashion.com sometimes gives a product a bare, generic source
    # name ("Jacket", "Bomber") that carries no usable signal at all, while
    # its own AI-generated description opens with the real product type
    # (confirmed live: a Stone Island item named just "Jacket" whose
    # description begins "Down jacket... premium duck down padding..." was
    # misclassified into the generic ジャケットその他 catch-all below).
    # Vest-style down pieces already have their own dedicated PIUMINO
    # SMANICATO/GILET rule, so they're excluded here to avoid overriding it.
    if description and re.search(r"\bDOWN\s+(JACKET|BOMBER|COAT|PARKA)\b", description, re.IGNORECASE) and not re.search(r"\b(VEST|GILET|SMANICAT[OA])\b", normalized):
        target_path = _m("アウター・ジャケット", "ダウンジャケット") if is_men else _w("アウター", "ダウンジャケット・コート")
        return "ダウンジャケット", target_path
    # Same failure mode as the down-jacket case above, different source
    # name pattern: labelsfashion.com named a product "Knit T-shirt -
    # Windbreaker" (matching the bare T-SHIRT rule below) while its own
    # description opens "Zip-up hoodie featuring a relaxed fit with a
    # drawstring hood" and lists a full-length front zipper and drawstring
    # hood — confirmed against the product photo to be a genuine full-zip
    # hooded sweatshirt, nothing like a T-shirt at all.
    if description and re.search(r"\bZIP-UP HOODIE\b", description, re.IGNORECASE):
        target_path = _m("トップス", "パーカー・フーディ") if is_men else _w("トップス", "パーカー・フーディ")
        return "パーカー", target_path
    # Same failure mode again, different source name pattern: labelsfashion.com
    # named a product "Hourglass Cargo Dress" (matching the DRESS/ABITO rule
    # below) while its own description opens "The Balenciaga Coats collection
    # presents..." and its bullet reads "Coat with a loose, comfortable
    # fit... designed for both function and fashion, making it a versatile
    # outerwear choice" — confirmed against the product photo to be worn as
    # an open overcoat/anorak layered on top of a shirt and tie, not a dress.
    # Skipped when the name itself already names a more specific coat
    # sub-type (confirmed live: labelsfashion.com's "Double Breasted
    # Trenchcoat" has "Coat with a timeless trench design..." in its own
    # description, which this check would otherwise downgrade from the
    # already-correct, more specific トレンチコート to the generic コート).
    if description and re.search(r"\bCOAT WITH\b", description, re.IGNORECASE) and "TRENCH" not in normalized:
        target_path = _m("アウター・ジャケット", "ピーコート") if is_men else _w("アウター", "コート")
        return "コート", target_path
    # Same failure mode again: labelsfashion.com named a product
    # "Semi-fitted Long Sleeve T-shirt" (matching the T-SHIRT rule below)
    # while its own description opens "Balenciaga Shirts redefine..." and
    # its bullet reads "Button-down front closure... Traditional point
    # collar" — confirmed against the product photo to be an ordinary
    # collared, full-button dress shirt, nothing like a T-shirt.
    if description and re.search(r"\bPOINT COLLAR\b", description, re.IGNORECASE):
        target_path = _m("トップス", "シャツ") if is_men else _w("トップス", "ブラウス・シャツ")
        return "シャツ", target_path
    # Same failure mode again: labelsfashion.com named a product "Bootleg"
    # alone (matching the JEANS/BOOTLEG denim-cut rule below) while its own
    # description opens "The Maison Margiela Socks bring..." and describes
    # a split-toe, knee-length design — confirmed against the product
    # photo to be the brand's signature Tabi socks, nothing to do with
    # denim. BUYMA's women's tree has no ソックス leaf at all (confirmed
    # against the category picker), so unlike the other overrides above
    # this always routes to the men's leaf regardless of the passed
    # `target` — the only reviewed category this product type has, and
    # still far more accurate than leaving it classified as jeans.
    if description and re.search(r"\bSOCKS\b", description[:120], re.IGNORECASE):
        return "ソックス", _m("ファッション雑貨・小物", "靴下・ソックス")
    for keywords, japanese_type, women_category, men_category in _PRODUCT_RULES:
        # Word-boundary match: a plain substring search would let a short
        # keyword like "PELLE" (Italian for leather) false-positive inside
        # an unrelated word (e.g. "Water-Repellent"), which is common in
        # English product names (confirmed live: an Ami Paris "Water-
        # Repellent...Overshirt" was misclassified as a leather jacket). An
        # optional trailing "S" is allowed before the closing boundary so a
        # singular keyword (e.g. "SNEAKER") still matches its common plural
        # product-listing form ("Sneakers") instead of falling through to a
        # wrong, more generic rule.
        if not any(re.search(rf"\b{re.escape(keyword)}S?\b", normalized) for keyword in keywords):
            continue
        if is_men:
            if men_category is None:
                raise CandidatePreparationError(
                    f"No reviewed men's BUYMA category rule for product: {source_name}"
                )
            return japanese_type, men_category
        # Symmetric with the men's branch above: a rule can leave
        # women_category unset (e.g. "SOCKS", which has no women's-tree
        # equivalent on BUYMA at all) and this raises the same clear,
        # catchable error rather than silently returning None as a category
        # path, which previously would have propagated into a crash further
        # downstream instead of a clean, skippable preparation error.
        if women_category is None:
            raise CandidatePreparationError(
                f"No reviewed women's BUYMA category rule for product: {source_name}"
            )
        return japanese_type, women_category
    raise CandidatePreparationError(f"No reviewed BUYMA category rule for product: {source_name}")


# ln-cc.com serves fully Japanese-native product data (name, description,
# color) instead of English/Italian source text, so classify_product()'s
# and classify_color()'s keyword vocabularies (built entirely from
# English/Italian words) don't apply to it at all. Unlike every other shop
# here, ln-cc.com's own product URL already encodes the site's own category
# taxonomy directly in its path — confirmed live:
# "/ja-jp/{メンズ|ウィメンズ}/{top-level}/{leaf}/{slug}.html", e.g.
# ".../ウィメンズ/バッグ/ハンドバッグ/marni-....html" — so category
# classification here is a direct lookup against that leaf rather than a
# keyword scan of the product name.
_LNCC_URL_CATEGORY = re.compile(r"/ja-jp/(メンズ|ウィメンズ)/([^/]+)/([^/]+)/[^/]+\.html")


def _lncc_leaf_from_url(product_url: str) -> tuple[str, str, str] | None:
    # product_url is stored percent-encoded (normalize_url()'s own
    # convention); the taxonomy segments only match once decoded back to
    # literal Japanese text.
    match = _LNCC_URL_CATEGORY.search(unquote(product_url))
    if not match:
        return None
    return match.group(1), match.group(2), match.group(3)


# One row per leaf category observed live across a broad multi-brand survey
# (13 brands, ~750 products, 2026-07-29) of ln-cc.com's own site taxonomy.
# Reuses the exact same BUYMA category paths already confirmed live
# elsewhere in this file for the equivalent product type wherever one
# exists; a handful of genuinely new leaves (bags, hats, generic jewelry)
# were checked directly against BUYMA's own category picker instead (see
# the accompanying comments below). women_category/men_category follow the
# same None-means-unsupported convention as _PRODUCT_RULES.
_LNCC_LEAF_CATEGORIES: dict[str, tuple[str, tuple[str, ...] | None, tuple[str, ...] | None]] = {
    # シューズ
    "スニーカー": ("スニーカー", _w("靴・シューズ", "スニーカー"), _m("靴・ブーツ・サンダル", "スニーカー")),
    # Men's 靴・ブーツ・サンダル tree (confirmed live) has no dedicated
    # slip-on leaf at all (サンダル/スニーカー/ドレスシューズ・革靴・ビジネ
    # スシューズ/ブーツ/その他 only), so men's falls back to the catch-all.
    "スリッポン": ("スリッポン", _w("靴・シューズ", "スリッポン"), _m("靴・ブーツ・サンダル", "靴・ブーツ・サンダルその他")),
    "ブーツ": ("ブーツ", _w("ブーツ", "ブーツその他"), _m("靴・ブーツ・サンダル", "ブーツ")),
    "サンダル": ("サンダル・ミュール", _w("靴・シューズ", "サンダル・ミュール"), _m("靴・ブーツ・サンダル", "サンダル")),
    "スライドサンダル": ("サンダル・ミュール", _w("靴・シューズ", "サンダル・ミュール"), _m("靴・ブーツ・サンダル", "サンダル")),
    "つっかけ式スリッパ": ("サンダル・ミュール", _w("靴・シューズ", "サンダル・ミュール"), _m("靴・ブーツ・サンダル", "サンダル")),
    "ヒールシューズ": ("パンプス", _w("靴・シューズ", "パンプス"), None),
    "フラットシューズ": ("フラットシューズ", _w("靴・シューズ", "フラットシューズ"), None),
    "ローファー": (
        "ローファー・オックスフォード",
        _w("靴・シューズ", "ローファー・オックスフォード"),
        _m("靴・ブーツ・サンダル", "ドレスシューズ・革靴・ビジネスシューズ"),
    ),
    "レースアップ": (
        "ローファー・オックスフォード",
        _w("靴・シューズ", "ローファー・オックスフォード"),
        _m("靴・ブーツ・サンダル", "ドレスシューズ・革靴・ビジネスシューズ"),
    ),
    # アパレル
    "tシャツ": ("Tシャツ", _w("トップス", "Tシャツ・カットソー"), _m("トップス", "Tシャツ・カットソー")),
    "パンツ": ("パンツ", _w("ボトムス", "パンツ"), _m("パンツ・ボトムス", "パンツ・ボトムスその他")),
    "スウェットシャツ": ("スウェット", _w("トップス", "スウェット・トレーナー"), _m("トップス", "スウェット・トレーナー")),
    "アウター": ("ジャケット", _w("アウター", "ジャケット"), _m("アウター・ジャケット", "ジャケットその他")),
    "コート": ("コート", _w("アウター", "コート"), _m("アウター・ジャケット", "ピーコート")),
    "ドレス": ("ワンピース", _w("ワンピース・オールインワン", "ワンピース"), None),
    "スカート": ("スカート", _w("ボトムス", "スカート"), None),
    "シャツ": ("シャツ", _w("トップス", "ブラウス・シャツ"), _m("トップス", "シャツ")),
    "トップス": ("トップス", _w("トップス", "トップスその他"), _m("トップス", "トップスその他")),
    "ポロシャツ": ("ポロシャツ", _w("トップス", "ポロシャツ"), _m("トップス", "ポロシャツ")),
    "ニットウェア": ("ニット・セーター", _w("トップス", "ニット・セーター"), _m("トップス", "ニット・セーター")),
    "ショートパンツ": ("ショートパンツ", _w("ボトムス", "ショートパンツ"), _m("パンツ・ボトムス", "ハーフ・ショートパンツ")),
    "デニム": ("デニム・ジーパン", _w("ボトムス", "デニム・ジーパン"), _m("パンツ・ボトムス", "デニム・ジーパン")),
    "トラックパンツ": ("パンツ", _w("ボトムス", "パンツ"), _m("パンツ・ボトムス", "スウェットパンツ")),
    "ジャケット": ("ジャケット", _w("アウター", "ジャケット"), _m("アウター・ジャケット", "ジャケットその他")),
    # Only 2 examples seen live, both loungewear-adjacent basics; BUYMA has
    # no equivalent leaf reviewed anywhere else in this file yet, so this is
    # deliberately left unsupported rather than guessed.
    "アンダーウェア": ("下着", None, None),
    # Imprecise (can't distinguish one-piece vs bikini vs trunks from the
    # leaf alone) but a safer default than leaving it unmapped; reuses the
    # same choices already confirmed live for COSTUME INTERO/BOXER SWIMMER.
    "スイムウェア": ("ワンピース水着", _w("水着・ビーチグッズ", "ワンピース水着"), _m("水着・ビーチグッズ", "水着")),
    # No dedicated athletic-wear/leggings leaf confirmed anywhere in this
    # file; the one live example was logo sport leggings, so パンツ is the
    # closest fit.
    "スポーツ": ("パンツ", _w("ボトムス", "パンツ"), _m("パンツ・ボトムス", "パンツ・ボトムスその他")),
    # バッグ (confirmed live against BUYMA's own category picker
    # 2026-07-29: レディース has トートバッグ/ハンドバッグ/ショルダーバッ
    # グ・ポシェット/バックパック・リュック/クラッチバッグ/かごバッグ/ボス
    # トンバッグ/パーティーバッグ/エコバッグ/バッグ・カバンその他; メンズ
    # has ショルダーバッグ/トートバッグ/ボストンバッグ/バックパック・リュ
    # ック/ビジネスバッグ・アタッシュケース/クラッチバッグ/エコバッグ/
    # バッグ・カバンその他 — note men's own leaf is "ショルダーバッグ", not
    # the "ショルダーバッグ・ポシェット" name used on the women's tree).
    "ショルダーバッグ": ("ショルダーバッグ", _w("バッグ・カバン", "ショルダーバッグ・ポシェット"), _m("バッグ・カバン", "ショルダーバッグ")),
    "クロスボディバッグ": ("ショルダーバッグ", _w("バッグ・カバン", "ショルダーバッグ・ポシェット"), _m("バッグ・カバン", "ショルダーバッグ")),
    "ポシェット": ("ショルダーバッグ", _w("バッグ・カバン", "ショルダーバッグ・ポシェット"), _m("バッグ・カバン", "ショルダーバッグ")),
    "ハンドバッグ": ("ハンドバッグ", _w("バッグ・カバン", "ハンドバッグ"), _m("バッグ・カバン", "バッグ・カバンその他")),
    # Confirmed live (2026-08-01): Miu Miu "マイクロボーレザーバッグ" (Micro
    # Bow bag) sits under this leaf — first mapped to the generic ハンド
    # バッグ leaf, but the product's own model photo shows it clipped to a
    # belt loop by a small leather tab, worn as a hip/bag charm rather than
    # carried as a standalone bag (user: "腰にぶら下げてるやん"). BUYMA has
    # no dedicated ミニバッグ leaf on either tree, so バッグチャーム (already
    # used for keyring-style charms elsewhere in this file) is the closer
    # fit than ハンドバッグ.
    "ミニバッグ": ("バッグチャーム", _w("財布・小物", "バッグチャーム"), _m("財布・雑貨", "雑貨・その他")),
    "トートバック": ("トートバッグ", _w("バッグ・カバン", "トートバッグ"), _m("バッグ・カバン", "トートバッグ")),
    "バックパック": ("バックパック・リュック", _w("バッグ・カバン", "バックパック・リュック"), _m("バッグ・カバン", "バックパック・リュック")),
    # アクセサリー
    "帽子": ("帽子", _w("帽子", "帽子・その他"), _m("帽子", "帽子その他")),  # refined by _lncc_hat_leaf() below
    "ジュエリー": ("アクセサリー", _w("アクセサリー", "アクセサリーその他"), _m("アクセサリー", "アクセサリーその他")),  # refined by _lncc_jewelry_leaf() below
    "財布": ("長財布", _w("財布・小物", "長財布"), _m("財布・雑貨", "長財布")),
    "ベルト": ("ベルト", _w("ファッション雑貨・小物", "ベルト"), _m("ファッション雑貨・小物", "ベルト")),
    "サングラス": ("サングラス", _w("アイウェア", "サングラス"), _m("アイウェア", "サングラス")),
    # Confirmed live (2026-08-01): BUYMA's men's ファッション雑貨・小物 tree
    # has no plain "スカーフ" leaf (unlike women's) — options are マフラー
    # (winter knit muffler), ストール, 手袋, ベルト, ネクタイ, ... A men's
    # "キューピッドモチーフ シルクスカーフ" (silk scarf) had been mapped to
    # マフラー, which reads as a winter knit item rather than a lightweight
    # silk scarf; ストール is the closer fit for this leaf's actual mix
    # (scarves/stoles/wraps), not specifically winter mufflers.
    "スカーフ＆ストール": ("スカーフ", _w("ファッション雑貨・小物", "スカーフ"), _m("ファッション雑貨・小物", "ストール")),
    "キーリング": ("キーホルダー・キーリング", _w("財布・小物", "キーホルダー・キーリング"), _m("財布・雑貨", "キーケース・キーリング")),
    # Confirmed live (2026-07-29): unlike the generic SOCKS keyword rule in
    # _PRODUCT_RULES above (women=None, "no women's-tree equivalent
    # exists"), BUYMA's women's tree does have a socks leaf — it just sits
    # under インナー・ルームウェア rather than ファッション雑貨・小物.
    "ソックス": ("ソックス", _w("インナー・ルームウェア", "タイツ・ソックス"), _m("ファッション雑貨・小物", "靴下・ソックス")),
    "手袋": ("手袋", _w("ファッション雑貨・小物", "手袋"), _m("ファッション雑貨・小物", "手袋")),
    # Confirmed live: the one example seen (a "vivienne-westwood-...-in-
    # black-vww0363007blk.html" listed under a "women" source despite its
    # own URL path being under メンズ) translated to "ヴィヴィアンのクラッ
    # チバッグ" (clutch bag) — women's own バッグ・カバン tree has no
    # briefcase-specific leaf, so クラッチバッグ is the closer fit; men's
    # tree has a dedicated ビジネスバッグ・アタッシュケース leaf instead.
    # Confirmed live (2026-07-30): the one example seen ("Vivienne Westwood
    # ...vww0363007blk", a croc-embossed frame bag with a top handle) was
    # initially mapped to クラッチバッグ on the strength of its own
    # translated name saying "クラッチバッグ" — but its own product photo
    # and description ("トップハンドル", top handle) show a proper framed
    # handbag with a carry handle, not a handleless clutch, so ハンドバッグ
    # is the closer fit for women; men's tree keeps the dedicated briefcase
    # leaf since that's the more literal reading of "ブリーフケース" there.
    "ブリーフケース": ("ハンドバッグ", _w("バッグ・カバン", "ハンドバッグ"), _m("バッグ・カバン", "ビジネスバッグ・アタッシュケース")),
}

# 帽子/ジュエリー are too generic on their own (BUYMA splits each into
# several sibling leaves); refined here by scanning the product's own
# Japanese name for a more specific word, falling back to the generic
# choice in _LNCC_LEAF_CATEGORIES above when none match.
_LNCC_HAT_KEYWORDS: tuple[tuple[str, str], ...] = (
    ("ビーニー", "ニットキャップ・ビーニー"),
    ("ニット帽", "ニットキャップ・ビーニー"),
    ("キャップ", "キャップ"),
    ("ストローハット", "ストローハット"),
    ("ベレー", "ベレー帽"),
    ("ハンチング", "ハンチング・キャスケット"),
    ("キャスケット", "ハンチング・キャスケット"),
    ("サンバイザー", "サンバイザー"),
    ("ハット", "ハット"),
)

_LNCC_JEWELRY_KEYWORDS_SHARED: tuple[tuple[str, str], ...] = (
    # "イヤリング"/"アンクレット" must be checked before the bare "リング"
    # keyword below — both contain "リング" as a literal substring
    # (confirmed live: an "オクタヴィエ イヤリング" earring and a "ローレラ
    # イ スタッド イヤリング" stud earring were both misclassified as
    # 指輪・リング because "リング" matched first).
    ("イヤリング", "イヤリング"),
    ("アンクレット", "アンクレット"),
    ("ピアス", "ピアス"),
    ("リング", "指輪・リング"),
    ("ブレスレット", "ブレスレット"),
    ("バングル", "バングル"),
)


def _lncc_hat_leaf(product_name: str, is_men: bool) -> str:
    for keyword, leaf in _LNCC_HAT_KEYWORDS:
        if keyword in product_name:
            if leaf == "サンバイザー" and not is_men:
                continue  # women's 帽子 tree has no サンバイザー leaf.
            return leaf
    return "帽子その他" if is_men else "帽子・その他"


def _lncc_jewelry_leaf(product_name: str, is_men: bool) -> str:
    for keyword, leaf in _LNCC_JEWELRY_KEYWORDS_SHARED:
        if keyword in product_name:
            return leaf
    if "ネックレス" in product_name or "ペンダント" in product_name or "チョーカー" in product_name:
        return "ネックレス・チョーカー" if is_men else "ネックレス・ペンダント"
    if not is_men and ("ヘアクリップ" in product_name or "ヘアピン" in product_name or "ヘアアクセ" in product_name):
        return "ヘアアクセサリー"
    # English fallback for the minority of ln-cc.com products that keep an
    # untranslated source name (confirmed live: "Celestia Small Pendant
    # Necklace" fell all the way through to アクセサリーその他 since every
    # keyword above is Japanese-only).
    upper = product_name.upper()
    if "EARRING" in upper:
        return "イヤリング"
    if "ANKLET" in upper:
        return "アンクレット"
    if "RING" in upper:
        return "指輪・リング"
    if "BRACELET" in upper:
        return "ブレスレット"
    if "BANGLE" in upper:
        return "バングル"
    if "NECKLACE" in upper or "PENDANT" in upper or "CHOKER" in upper:
        return "ネックレス・チョーカー" if is_men else "ネックレス・ペンダント"
    return "アクセサリーその他"


# トップス is LN-CC's catch-all leaf for tops that don't have their own
# dedicated leaf (tank tops, polos, vests, pullovers, ...) — refined here
# by scanning the product's own Japanese name for an unambiguous specific
# word, falling back to the generic トップスその他 choice in
# _LNCC_LEAF_CATEGORIES above when none match.
#
# Confirmed live (2026-07-31): "90年代リブタンクトップ" sat under the
# generic トップスその他 leaf despite its own name saying タンクトップ
# directly; a wider sweep of the local トップス batch found the same gap
# for "長袖ポロシャツ" (ポロシャツ) and "Monday ベスト" (ベスト・ジレ).
#
# Confirmed live (2026-08-01): a Max Mara-heavy sweep found the same gap
# for "ウエストコート" (waistcoat — a different transliteration than "ベス
# ト" so the existing keyword doesn't catch it), "ブラウス", "カーディガ
# ン", and generic knit tops ("ニットトップ"/"ニットカーディガン"/etc, all
# falling to the more specific カーディガン rule first where both match).
_LNCC_TOP_KEYWORDS: tuple[tuple[str, str], ...] = (
    ("タンクトップ", "タンクトップ"),
    ("ポロシャツ", "ポロシャツ"),
    ("カーディガン", "カーディガン"),
    ("ウエストコート", "ベスト・ジレ"),
    ("ベスト", "ベスト・ジレ"),
    ("ブラウス", "ブラウス・シャツ"),
    ("プルオーバー", "ニット・セーター"),
    ("ニット", "ニット・セーター"),
)


def _lncc_top_leaf(product_name: str) -> str:
    for keyword, leaf in _LNCC_TOP_KEYWORDS:
        if keyword in product_name:
            return leaf
    return "トップスその他"


# 財布 is too generic on its own (LN-CC bundles bifold wallets, card
# holders, and coin purses into the same leaf as long wallets) — refined
# here by scanning the product's own Japanese name AND description for a
# more specific word, falling back to the generic 長財布 choice in
# _LNCC_LEAF_CATEGORIES above when none match.
#
# Confirmed live (2026-07-31): two BUYMA drafts flagged by the user as
# wrong — "ロゴプレート二つ折り財布" (name says 二つ折り directly) and
# "スリムカードホルダー" (name says カードホルダー directly) — were both
# sitting under the generic 長財布 leaf. A wider sweep of the local 財布
# batch also found fold-style info that only appears in the description,
# not the product name (e.g. "タンブル ミニ ウォレット"'s own name gives no
# clue, but its description spells out "二つ折り構造").
_LNCC_WALLET_KEYWORDS: tuple[tuple[str, str], ...] = (
    ("バイフォールド", "折りたたみ財布"),
    ("バイフォード", "折りたたみ財布"),
    ("二つ折り", "折りたたみ財布"),
    ("三つ折り", "折りたたみ財布"),
    ("カードホルダー", "カードケース・名刺入れ"),
    ("カードケース", "カードケース・名刺入れ"),
    ("名刺入れ", "カードケース・名刺入れ"),
    ("コインケース", "コインケース・小銭入れ"),
    ("コインパース", "コインケース・小銭入れ"),
    ("小銭入れ", "コインケース・小銭入れ"),
)


def _lncc_wallet_leaf(product_name: str, description: str) -> str:
    text = f"{product_name} {description}"
    for keyword, leaf in _LNCC_WALLET_KEYWORDS:
        if keyword in text:
            return leaf
    return "長財布"


def _lncc_is_wallet_shaped_bag(description: str) -> bool:
    # Confirmed live (2026-07-31): "タングルウォレット" (Jil Sander) sits
    # under LN-CC's 財布 leaf by name, but its own description says
    # "クロスボディバッグ" and the product photo shows a long shoulder
    # strap — a wallet-on-a-chain style bag, not an actual wallet.
    return "クロスボディバッグ" in description or "ショルダーバッグ" in description


def _lncc_is_hooded(product_name: str) -> bool:
    # Confirmed live: LN-CC's own "スウェットシャツ" leaf bundles genuinely
    # hooded pieces in with plain crewneck sweatshirts (both "バットウィング
    # パーカー" and "アシュトップ フーディッド スウェットシャツ" — the
    # latter's own description spells out "調節可能なドローストリングフー
    # ド", an adjustable drawstring hood — sat under this leaf), so a hood
    # mention in the product's own name routes it to パーカー・フーディ
    # instead of taking the leaf at face value.
    return "パーカー" in product_name or "フーディ" in product_name


def classify_lncc_product(
    product_url: str, product_name: str, target: str, *, description: str = ""
) -> tuple[str, tuple[str, ...]]:
    """Category classification for ln-cc.com, using its own URL taxonomy instead of keyword matching.

    See the module comment above _LNCC_LEAF_CATEGORIES for why this shop
    needs a separate path from classify_product().
    """
    parsed = _lncc_leaf_from_url(product_url)
    if parsed is None:
        raise CandidatePreparationError(f"Could not parse ln-cc.com category from URL: {product_url}")
    gender, _cat1, leaf = parsed
    # The URL's own gender segment is authoritative, not the `target`
    # argument (sourced from the collection CSV's `product.target` field).
    # Confirmed live (2026-08-01): "バッグチャーム"/"x New Balance 530
    # スニーカー" were stored as レディースファッション even though their own
    # LN-CC URLs are under /メンズ/ — the CSV's target column can be
    # mistagged (e.g. a men's-section source collected under a stale
    # "women" config row), while ln-cc.com's own URL never lies about
    # which gender tree a product sits on.
    is_men = gender == "メンズ"
    entry = _LNCC_LEAF_CATEGORIES.get(leaf)
    if entry is None:
        raise CandidatePreparationError(f"No reviewed BUYMA category rule for ln-cc.com leaf: {leaf}")
    japanese_type, women_category, men_category = entry
    if leaf == "帽子":
        specific = _lncc_hat_leaf(product_name, is_men)
        japanese_type = specific
        women_category = _w("帽子", specific) if not is_men else women_category
        men_category = _m("帽子", specific) if is_men else men_category
    elif leaf == "ジュエリー":
        specific = _lncc_jewelry_leaf(product_name, is_men)
        japanese_type = specific
        women_category = _w("アクセサリー", specific) if not is_men else women_category
        men_category = _m("アクセサリー", specific) if is_men else men_category
    elif leaf == "スウェットシャツ" and _lncc_is_hooded(product_name):
        japanese_type = "パーカー"
        women_category = _w("トップス", "パーカー・フーディ")
        men_category = _m("トップス", "パーカー・フーディ")
    elif leaf == "トップス":
        specific = _lncc_top_leaf(product_name)
        japanese_type = specific
        women_category = _w("トップス", specific)
        men_category = _m("トップス", specific)
    elif leaf == "スカーフ＆ストール" and is_men and ("マフラー" in product_name or "ウール" in product_name):
        # Confirmed live: unlike the silk-scarf case in the module comment
        # above _LNCC_LEAF_CATEGORIES, "フリンジ ウールマフラー" (Fringe Wool
        # Muffler) genuinely is a winter knit muffler, so it keeps マフラー
        # instead of being swept into the new ストール default.
        men_category = _m("ファッション雑貨・小物", "マフラー")
    elif leaf == "財布" and _lncc_is_wallet_shaped_bag(description):
        japanese_type = "ショルダーバッグ"
        women_category = _w("バッグ・カバン", "ショルダーバッグ・ポシェット")
        men_category = _m("バッグ・カバン", "ショルダーバッグ")
    elif leaf == "財布":
        specific = _lncc_wallet_leaf(product_name, description)
        japanese_type = specific
        women_category = _w("財布・小物", specific)
        men_category = _m("財布・雑貨", specific)
    if is_men:
        if men_category is None:
            raise CandidatePreparationError(f"No reviewed men's BUYMA category rule for ln-cc.com leaf: {leaf}")
        return japanese_type, men_category
    if women_category is None:
        raise CandidatePreparationError(f"No reviewed women's BUYMA category rule for ln-cc.com leaf: {leaf}")
    return japanese_type, women_category


# ln-cc.com's own JSON-LD "color" field is already a short Japanese color
# word (confirmed live: "ブラック", "ブラウン", "パープル", "ピンク", ...)
# rather than free English/Italian prose, so classify_color()'s keyword
# scan doesn't apply — most values already exactly match one of the BUYMA
# color-family names used as _COLOR_RULES's own result values throughout
# this file, and are used directly; the handful of confirmed live
# variants below (kanji single-character colors, occasional English
# fallback when a product lacks Japanese localization, and named shades)
# are normalized to the same (family, name) shape first.
_LNCC_COLOR_FAMILIES = frozenset(
    {
        "ブラック", "ホワイト", "グレー", "ネイビー", "ブルー", "レッド", "グリーン", "ブラウン",
        "ベージュ", "ピンク", "パープル", "イエロー", "オレンジ", "カーキ", "ゴールド", "シルバー",
        "マルチカラー", "クリア",
    }
)

_LNCC_COLOR_NORMALIZATION: dict[str, tuple[str, str]] = {
    "黒": ("ブラック", "ブラック"), "白": ("ホワイト", "ホワイト"), "青": ("ブルー", "ブルー"),
    "赤": ("レッド", "レッド"), "緑": ("グリーン", "グリーン"), "紫": ("パープル", "パープル"),
    "黄色": ("イエロー", "イエロー"), "黄": ("イエロー", "イエロー"), "金": ("ゴールド", "ゴールド"),
    "銀": ("シルバー", "シルバー"), "茶": ("ブラウン", "ブラウン"), "灰色": ("グレー", "グレー"),
    "black": ("ブラック", "ブラック"), "white": ("ホワイト", "ホワイト"), "pink": ("ピンク", "ピンク"),
    "red": ("レッド", "レッド"), "blue": ("ブルー", "ブルー"), "green": ("グリーン", "グリーン"),
    "grey": ("グレー", "グレー"), "gray": ("グレー", "グレー"), "brown": ("ブラウン", "ブラウン"),
    "beige": ("ベージュ", "ベージュ"), "navy": ("ネイビー", "ネイビー"), "purple": ("パープル", "パープル"),
    "gold": ("ゴールド", "ゴールド"), "silver": ("シルバー", "シルバー"), "yellow": ("イエロー", "イエロー"),
    "orange": ("オレンジ", "オレンジ"), "multi": ("マルチカラー", "マルチカラー"),
    "ライトブルー": ("ブルー", "ライトブルー"), "ダークブラウン": ("ブラウン", "ダークブラウン"),
    "ダークネイビー": ("ネイビー", "ダークネイビー"), "ライトグレー": ("グレー", "ライトグレー"),
    "ダークグレー": ("グレー", "ダークグレー"), "キャメル": ("ベージュ", "キャメル"),
    "タン": ("ブラウン", "タン"), "オフホワイト": ("ホワイト", "オフホワイト"), "アイボリー": ("ホワイト", "アイボリー"),
    "ワイン": ("レッド", "ワイン"), "バーガンディ": ("レッド", "バーガンディ"), "モカ": ("ブラウン", "モカ"),
    "ライラック": ("パープル", "ライラック"), "ラベンダー": ("パープル", "ラベンダー"),
    "クリーム": ("ベージュ", "クリーム"), "violet": ("パープル", "バイオレット"),
    "dark grey": ("グレー", "ダークグレー"), "dark gray": ("グレー", "ダークグレー"),
    "ダークブルー": ("ブルー", "ダークブルー"),
    "camel": ("ベージュ", "キャメル"), "bordeaux": ("レッド", "ボルドー"), "ボルドー": ("レッド", "ボルドー"),
}


# Same rationale as _PATTERN_FABRIC_KEYWORDS above (English/Italian
# shops): a pattern-fabric mention anywhere in the product's own name
# overrides whatever single base color ln-cc.com's own "color" field
# states, since that field only names the dominant/base tone (e.g.
# confirmed live: "フレアード・チェック・クロップドパンツ" — a check/plaid
# pants in beige/red/navy/blue — had color="ベージュ", which is technically
# the base tone but reads nothing like the actual multi-color check weave
# a buyer sees in the photo).
_LNCC_PATTERN_KEYWORDS = (
    "チェック", "プリント", "花柄", "フローラル", "ヒョウ柄", "レオパード", "タータン", "ハウンドトゥース",
    # "ストライプ" (confirmed live: a Jil Sander polo whose description
    # explicitly says "細かいストライプ柄" — a fine multi-color woven
    # stripe pattern, not a solid garment — had its own LN-CC-assigned
    # color of "赤" kept as-is despite the photo showing a white/black
    # base with only thin red accent stripes, nowhere near red overall).
    "ストライプ",
)


def classify_lncc_color(raw_color: str, product_name: str = "", description: str = "") -> tuple[str, str]:
    # Confirmed live (2026-07-31): "ラドラーショーツ" (a navy/multi-color
    # floral-striped print short) had color="ブラウン" — its own name
    # carries no pattern hint, but its description spells out "プリント"
    # directly. The pattern check must scan both, not just the name, since
    # LN-CC often puts the fabric-pattern word only in the description.
    #
    # "ロゴプリント"/"グラフィックプリント" are excluded before the scan:
    # both describe a printed graphic/logo on an otherwise solid-color base
    # (confirmed live: a black "サンクラシックTシャツ" whose description
    # says "グラフィックプリントディテール" is a plain black tee with a
    # white/pink graphic on the chest, not a multi-color allover pattern —
    # matching a "ロゴプリント" tote bag/sweatshirt/t-shirt group that would
    # otherwise false-positive the same way).
    text = f"{product_name} {description}".replace("ロゴプリント", "").replace("グラフィックプリント", "")
    if any(keyword in text for keyword in _LNCC_PATTERN_KEYWORDS):
        return "マルチカラー", "マルチカラー"
    color = " ".join(raw_color.split())
    if not color:
        raise CandidatePreparationError("ln-cc.com product has no color value")
    if color in _LNCC_COLOR_FAMILIES:
        return color, color
    normalized = _LNCC_COLOR_NORMALIZATION.get(color) or _LNCC_COLOR_NORMALIZATION.get(color.casefold())
    if normalized:
        return normalized
    raise CandidatePreparationError(f"No reviewed ln-cc.com color mapping for: {raw_color}")


def _lncc_title(brand: str, product_type: str, source_name: str, color_name: str) -> str:
    """Title builder for ln-cc.com, bypassing _title()'s English/Italian-only descriptor logic.

    _model_descriptor() (used by _title() for every other shop) extracts a
    model/style descriptor by stripping known English/Italian keywords word
    by word using \\b-bounded regexes — which requires spaces between words
    to find a boundary at all. ln-cc.com's own Japanese product names have
    no such spaces (e.g. "クラシックオーブスニーカー" is one unbroken run of
    characters), so none of those strips ever match and the *entire* source
    name passes through untouched as the "descriptor" — duplicating the
    product type whenever the name happens to already end with it
    (confirmed live: "Vivienne Westwood クラシックオーブスニーカー
    スニーカー", reported by a buyer, and several more of the same shape in
    the same batch).

    ln-cc.com's source name is already a complete, well-formed Japanese
    product name on its own (unlike the fragmentary English source names
    _model_descriptor() was built for), so this simply reuses it as-is —
    only appending product_type when it isn't already present as a literal
    substring, and trimming color/name for BUYMA's 60-width title limit the
    same way _title() does.
    """
    name = source_name.strip()
    if brand and name.upper().startswith(brand.upper()):
        name = name[len(brand):].strip()
    # A catch-all fallback label ("トップスその他", "アクセサリーその他",
    # "帽子・その他", ...) reads as a raw, unhelpful bucket name when
    # appended to a customer-facing title (confirmed live 2026-08-01: "Max
    # Mara ブラック Denver ウエストコート トップスその他"), so it's treated
    # the same as no product_type at all rather than appended.
    if product_type.endswith("その他"):
        product_type = ""
    # BUYMA category names are often compound ("キーホルダー・キーリング",
    # "サンダル・ミュール"); the source name only needs to already cover one
    # half of that compound (e.g. "...キーリング") to make appending the
    # whole product_type redundant, not just an exact full-string match.
    type_already_present = bool(product_type) and (
        product_type in name or any(part and part in name for part in product_type.split("・"))
    )
    if not product_type or type_already_present:
        name_with_type = name
    else:
        name_with_type = f"{name} {product_type}" if name else product_type

    def build(*, with_name: bool, with_color: bool) -> str:
        parts = [brand]
        if with_color and color_name:
            parts.append(color_name)
        if with_name and name_with_type:
            parts.append(name_with_type)
        elif not with_name:
            parts.append(product_type)
        return " ".join(part for part in parts if part)

    for with_name, with_color in ((True, True), (True, False), (False, True), (False, False)):
        title = build(with_name=with_name, with_color=with_color)
        if _buyma_title_length(title) <= 60:
            return title
    raise CandidatePreparationError(f"Generated BUYMA title exceeds 60 characters: {title}")


# Stops at the next bullet ("•", the separator TheDoubleF/Bottega Veneta
# etc. use between feature lines instead of real newlines) rather than a
# bare ".+$": without this, since the whole description is one physical
# line, ".+$" swallowed everything after "Color:" all the way to the true
# end of the description instead of just the color value itself (confirmed
# live: "Color: Fleece Mélange• Long sleeves• V-neck..." captured the
# entire remaining bullet list as the "authoritative" color text, which
# then failed to match any _COLOR_RULES keyword even though the color
# itself, e.g. "Mélange", was right there at the start).
_COLOUR_SUFFIX = re.compile(r"COLOU?R\s*:\s*([^•]+)")


# Maison Margiela uses purely numeric (or T-prefixed) color codes instead
# of descriptive names on labelsfashion.com (e.g. "Color: 100", "Color:
# 961") — a well-known house convention, confirmed live against product
# photos for each code below rather than assumed from general knowledge.
# These codes never match the descriptive-word vocabulary in _COLOR_RULES,
# so every Maison Margiela item using one fell through to 色指定なし until
# a buyer flagged one (a "100" shirt, confirmed white on inspection).
# Checked only when the brand is Maison Margiela, before the normal
# free-text scan below.
_MAISON_MARGIELA_COLOR_CODES: dict[str, tuple[str, str]] = {
    "100": ("ホワイト", "ホワイト"),
    "102": ("ホワイト", "ホワイト"),
    "103": ("ホワイト", "アイボリー"),
    "511": ("ネイビー", "ネイビー"),
    "900": ("ブラック", "ブラック"),
    "961": ("ブラック", "ブラック"),
    "T8013": ("ネイビー", "ネイビー"),
}


def classify_color(product: Product) -> tuple[str, str]:
    """Map the source color (or name/description keywords) to a BUYMA color.

    Multi-color source strings (e.g. "Purple/Grey/Blk") list their primary
    color first, so matches are picked by *earliest position in the text*
    rather than by _COLOR_RULES's own ordering — otherwise a color rule that
    merely happens to sit earlier in the list (e.g. grey before purple) can
    win over the color the source actually lists first.

    An explicit "Colour: X" suffix (common in flannels.com descriptions) is
    checked before the rest of the description: incidental color words
    describing a detail earlier in the text (e.g. "White stitching at the
    back", "iconic Green and Red Web design") would otherwise outrank the
    garment's actual, authoritative stated color.

    If the product's own color field or a "Colour: X" suffix is present but
    its value isn't in _COLOR_RULES's vocabulary yet (e.g. a name like
    "Soothing Sea"), this stops there rather than falling through to scan
    the free-text description/name — otherwise an incidental color word
    elsewhere in the text (again, a stitching or trim detail, not the
    garment's own color) would win by default, which is worse than admitting
    the color isn't recognized.

    Raises CandidatePreparationError when no rule matches, so the owner can
    extend _COLOR_RULES instead of the tool guessing a wrong color.
    """
    if "MARGIELA" in product.brand.upper():
        margiela_match = _MAISON_MARGIELA_COLOR_CODES.get((product.color or "").strip().upper())
        if margiela_match:
            return margiela_match
    colour_suffix_match = _COLOUR_SUFFIX.search((product.description or "").upper())
    colour_suffix = colour_suffix_match.group(1) if colour_suffix_match else ""
    authoritative_texts = [t for t in (product.color, colour_suffix) if (t or "").strip()]
    fallback_texts = [product.name, product.description]
    texts = authoritative_texts if authoritative_texts else fallback_texts
    for text in texts:
        # Accents are stripped (matching the same normalization already
        # used for titles/descriptions elsewhere) so an accented source
        # value like "écru" or "Mélange" still matches the plain-ASCII
        # keyword vocabulary below (confirmed live: "écru" alone, with no
        # other color word anywhere in the text, fell through to no match).
        normalized = " ".join(_strip_diacritics(text or "").upper().split())
        if not normalized:
            continue
        best_index: int | None = None
        best_result: tuple[str, str] | None = None
        pattern_fabric_found = False
        for keywords, result in _COLOR_RULES:
            for keyword in keywords:
                # Word-boundary match: a plain substring search would let a
                # short color keyword like "RED" false-positive inside an
                # unrelated word (e.g. "stRUCTUREd", "covERED", "tailoRED"),
                # which is common in English product descriptions. The
                # trailing boundary only requires "not followed by another
                # letter" (not a strict \b) since some sites glue a numeric
                # colorway code directly onto the color name with no space
                # (e.g. "Black1000"), which \b would otherwise reject.
                match = re.search(rf"\b{re.escape(keyword)}(?![A-Z])", normalized)
                if match is None:
                    continue
                if keyword in _PATTERN_FABRIC_KEYWORDS:
                    pattern_fabric_found = True
                if best_index is None or match.start() < best_index:
                    best_index = match.start()
                    best_result = result
        if pattern_fabric_found:
            return "マルチカラー", "マルチカラー"
        if best_result is not None:
            family, name = best_result
            modifier = _adjacent_shade_modifier(normalized, best_index)
            return family, f"{modifier}{name}" if modifier else name
    raise CandidatePreparationError(
        f"No color rule matched product {product.sku}: color={product.color!r} name={product.name!r}"
    )


# A qualifier word immediately next to the matched color keyword (e.g.
# "Dark" in "Dark Green", "Mil" in "Verde Mil") is folded into color_name
# only — color_family stays the plain base color, since that's the only
# vocabulary BUYMA's own family dropdown accepts. Without this, genuinely
# different shades collapse to an identical color_name with no way to tell
# them apart (confirmed live: five distinct Stone Island T-shirt colorways —
# Military Green, Light Green, Dark Green, Olive Green, Sage — all showed as
# identical "グリーン" listings). Single-letter "L"/"O" (this site's own
# abbreviation for Light/Olive, e.g. "L Green", "O Green") are included
# despite the false-positive risk of a bare single letter, since the
# adjacency check only ever fires right next to an already-matched color
# keyword within this narrowly-scoped authoritative color text (never
# free-roaming description prose) — confirmed live these are exactly what
# this site uses them for.
_COLOR_SHADE_MODIFIERS = (
    ("DARK", "ダーク"), ("DK", "ダーク"), ("DEEP", "ディープ"),
    ("LIGHT", "ライト"), ("L", "ライト"), ("PALE", "ペール"), ("BRIGHT", "ブライト"),
    ("MILITARY", "ミリタリー"), ("MIL", "ミリタリー"), ("OLIVE", "オリーブ"), ("O", "オリーブ"),
    ("SAGE", "セージ"), ("SKY", "スカイ"), ("SLATE", "スレート"),
    ("ASH", "アッシュ"), ("COAL", "コール"), ("IVORY", "アイボリー"),
)


def _adjacent_shade_modifier(text: str, color_index: int) -> str:
    words = list(re.finditer(r"\S+", text))
    color_word_index = next(
        (i for i, word in enumerate(words) if word.start() <= color_index < word.end()), None
    )
    if color_word_index is None:
        return ""
    neighbors = []
    if color_word_index > 0:
        neighbors.append(words[color_word_index - 1].group())
    if color_word_index + 1 < len(words):
        neighbors.append(words[color_word_index + 1].group())
    for neighbor in neighbors:
        for keyword, katakana in _COLOR_SHADE_MODIFIERS:
            if neighbor == keyword:
                return katakana
    return ""


def write_package_queue(folders: list[Path], path: Path) -> None:
    if len(folders) != len(set(folders)):
        raise CandidatePreparationError("Prepared package queue contains duplicates")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps({"packages": [str(folder.resolve()) for folder in folders]}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


#  A second brand name joined with a bare "X"/"x" (e.g. "Rick Owens x
# Moncler Flight Parka") signals a collaboration piece; buyers specifically
# search for the collaborating brand, so it needs to appear in the title
# even though `brand` (from the source site) only names the primary house.
_COLLAB_BRAND_PATTERN = re.compile(r"(?<!\w)[xX](?!\w) +([A-Z][a-z]+)")


def recompute_title(brand: str, source_name: str, color_name: str = "") -> str:
    """Recompute a package's 商品名 from scratch using the current _title()
    logic, given only the fields already stored in an existing package's
    listing_data.json — used to refresh already-drafted listings' titles
    after a _title() formatting fix, without redrafting the whole listing.
    """
    product_type, _ = classify_product(source_name)
    return _title(brand, product_type, source_name, color_name)


def _title(brand: str, product_type: str, source_name: str, color_name: str = "") -> str:
    features = []
    upper = source_name.upper()
    # Matched against the original-case source_name (not `upper`) so the
    # capitalized-word boundary reliably isolates a single collaborating
    # brand name, e.g. "Rick Owens x Moncler Flight Parka" -> "Moncler".
    collab_match = _COLLAB_BRAND_PATTERN.search(source_name)
    if collab_match and collab_match.group(1).upper() != brand.upper():
        features.append(f"{collab_match.group(1)}コラボ")
    translations = (
        ("REVERSIBILE", "リバーシブル"), ("FLOREALE", "フローラル"), ("PAILLETTES", "スパンコール"),
        ("DENIM", "デニム"), ("LUNGA", "長袖"), ("CORTA", "半袖"), ("LOGO", "ロゴ"),
        ("LANA MERINO", "メリノウール"), ("LANA", "ウール"), ("SETA", "シルク"),
        ("COTONE", "コットン"), ("RIGHE", "ストライプ"), ("DRAPPEGGIO", "ドレープ"),
        ("DOPPIOPETTO", "ダブルブレスト"),
        # English-language equivalents, needed for English-language source
        # sites (e.g. flannels.com) where the Italian keywords above never match.
        ("REVERSIBLE", "リバーシブル"), ("FLORAL", "フローラル"), ("SEQUIN", "スパンコール"),
        ("LONG SLEEVE", "長袖"), ("SHORT SLEEVE", "半袖"), ("MERINO WOOL", "メリノウール"),
        ("WOOL", "ウール"), ("SILK", "シルク"), ("COTTON", "コットン"), ("STRIPE", "ストライプ"),
        # The word-boundary matching used below requires "not followed by
        # another letter", so the adjectival "-D" form needs its own
        # explicit entry — "STRIPE" alone no longer matches inside
        # "STRIPED" the way a plain substring check used to (confirmed
        # live: this regressed "striped" back to raw untranslated text
        # once the stricter matching below was added to stop "LOW" from
        # false-positiving inside "YELLOW").
        ("STRIPED", "ストライプ"), ("STRIPES", "ストライプ"), ("SEQUINS", "スパンコール"),
        ("DOUBLE BREASTED", "ダブルブレスト"), ("DOWN", "ダウン"), ("QUILTED", "キルティング"),
        ("LINEN", "リネン"),
        # A hyphenated spelling ("double-breasted") is a different literal
        # substring than the spaced "DOUBLE BREASTED" above and needs its
        # own entry (confirmed live: several AMI PARIS/Maison Margiela
        # titles kept the raw English "double-breasted" untranslated
        # because only the spaced form was ever in this list).
        ("DOUBLE-BREASTED", "ダブルブレスト"),
        ("SINGLE BREASTED", "シングルブレスト"), ("SINGLE-BREASTED", "シングルブレスト"),
        # Generic garment-construction/material adjectives confirmed live
        # left untranslated in generated titles (e.g. "padded polyamide
        # ダウンジャケット", "Dumbo distressed サンダル・ミュール", "Avenue
        # Sock patent サンダル・ミュール", "City Arena lambskin
        # バレエシューズ") — these describe a construction detail or fabric,
        # not a product-line/model name, so unlike a proper noun they
        # should always translate rather than being preserved as-is.
        ("DISTRESSED", "ダメージ加工"), ("PATENT", "パテント"), ("LAMBSKIN", "ラムスキン"),
        ("PLEATED", "プリーツ"), ("CROPPED", "クロップド"), ("DRAPED", "ドレープ"),
        ("RIBBED", "リブ"), ("PADDED", "パデッド"), ("EMBROIDERED", "刺繍"),
        ("JOGGING", "ジョギング"), ("CREPE", "クレープ"), ("BLEACHED", "ブリーチ"),
        ("POLYAMIDE", "ポリアミド"), ("CASHMERE", "カシミヤ"), ("VISCOSE", "ビスコース"),
        # A second, much larger sweep (confirmed live across the full
        # ~500-draft history, not just one batch) found many more generic
        # construction/fit/fabric words left untranslated the same way —
        # bare "T" appears too (not a color/model name, just leftover
        # "T-Shirt"/"T Shirt" residue once other rules already consumed
        # the rest of that phrase), so it's included below alongside the
        # rest even though it's a single letter.
        ("REGULAR FIT", "レギュラーフィット"), ("SLIM FIT", "スリムフィット"),
        ("MEDIUM-FIT", "ミディアムフィット"), ("REGULAR", "レギュラー"), ("FIT", "フィット"),
        ("LOW", "ロー"), ("MAXI", "マキシ"), ("JERSEY", "ジャージー"), ("TRACKSUIT", "トラックスーツ"),
        ("TRACK", "トラック"), ("HOODED", "フード付き"), ("HOOD", "フード"),
        ("WOVEN", "ウーブン"), ("WRAP", "ラップ"), ("PRINT", "プリント"), ("PRINTED", "プリント"),
        ("ZIP-UP", "ジップアップ"), ("LOOP", "ループ"), ("SPORTS", "スポーツ"),
        ("JOGGER", "ジョガー"), ("LONG-SLEEVED", "長袖"), ("LONG", "ロング"),
        ("BAGGY", "バギー"), ("TECH", "テック"), ("TECHNICAL", "テクニカル"),
        ("SIDE", "サイド"), ("FABRIC", "ファブリック"), ("CLASSIC", "クラシック"),
        ("COLOURED", "カラー"), ("STRETCH", "ストレッチ"), ("STRETCHED", "ストレッチ"), ("TWEED", "ツイード"),
        ("SOFT", "ソフト"), ("WIDE-LEG", "ワイド"), ("WIDE LEG", "ワイド"), ("WIDE", "ワイド"),
        ("SLIM", "スリム"), ("SWIM", "スイム"),
        ("KNIT", "ニット"), ("KNITTED", "ニット"), ("KNOT", "ノット"), ("KNOTTED", "ノット"), ("CARGO", "カーゴ"),
        ("EXTREME", "エクストリーム"), ("STANDARD", "スタンダード"), ("FOLDED", "折り返し"),
        ("DUSTBAG", "ダストバッグ"), ("PLAITED", "編み込み"), ("STUDDED", "スタッズ"),
        ("CRINKLED", "クリンクル"), ("MELANGE", "メランジ"), ("STRAIGHT-LEG", "ストレート"),
        ("WASH", "ウォッシュ"), ("HIGH-WAISTED", "ハイウエスト"), ("NAPPA", "ナッパ"),
        ("PINSTRIPED", "ピンストライプ"), ("CUFF", "カフス"), ("OPTICAL", "オプティカル"),
        ("STRING", "ストリング"), ("COMPACT", "コンパクト"), ("V-NECK", "Vネック"),
        ("BASIC", "ベーシック"), ("RIB", "リブ"), ("MIRROR", "ミラー"),
        ("OFF-SHOULDER", "オフショルダー"), ("BOAT-NECK", "ボートネック"),
        ("SHORT-SLEEVE", "半袖"), ("SHORT", "ショート"), ("WAIST", "ウエスト"),
        ("LACE-UP", "レースアップ"), ("DRILL", "ドリル"), ("ONE-SHOULDER", "ワンショルダー"),
        ("POPLIN", "ポプリン"), ("FLEECE", "フリース"), ("SLEEVELESS", "ノースリーブ"),
        ("MESSY", "メッシー"), ("SPRAY", "スプレー"), ("CUT-OUT", "カットアウト"),
        ("TURN-UP", "折り返し"), ("CALFSKIN", "カーフスキン"), ("CALF", "カーフ"),
        ("RECTANGULAR", "レクタングル"), ("METALLIC", "メタリック"), ("HYBRID", "ハイブリッド"),
        ("VICHY-PATTERN", "ヴィシー柄"), ("ANTIQUE", "アンティーク"),
    )
    matched_feature_keywords = []
    for source, japanese in translations:
        # "DOWN" is a plain substring of "BUTTON-DOWN" (a shirt collar
        # style, unrelated to down insulation); confirmed live this
        # mislabeled an AMI PARIS Oxford cotton shirt as down-filled.
        if source == "DOWN" and re.search(r"BUTTON[\s-]?DOWN", upper):
            continue
        # A leading \b plus "not followed by another letter" (rather than a
        # plain substring check) — short keywords like "LOW" or "RIB" are
        # themselves substrings of unrelated words ("YELLOW", "DESCRIBE"),
        # and a bare substring match let "YELLOW" wrongly add a "ロー"
        # (Low) feature to a plain yellow sneaker's title (confirmed live).
        # The trailing check only blocks a following letter (not a strict
        # \b) so a hyphen-glued compound like "WIDE-LEG" still matches on
        # "WIDE" alone.
        if re.search(rf"\b{re.escape(source)}(?![A-Za-z])", upper) and japanese not in features:
            features.append(japanese)
            matched_feature_keywords.append(source)
    descriptor = _model_descriptor(source_name, product_type, matched_feature_keywords, brand)
    descriptor_candidates = _descriptor_fit_candidates(descriptor)

    def build(*, descriptor_text: str, with_features: int, with_color: bool) -> str:
        parts = [brand]
        if with_color and color_name:
            parts.append(color_name)
        parts.extend(features[:with_features])
        if descriptor_text:
            parts.append(descriptor_text)
        parts.append(product_type)
        return " ".join(parts)

    # Descriptor candidates are tried from most to least complete at each
    # feature-count tier, so a title that's merely a little too long trims
    # the descriptor word-by-word (keeping the model code/product-line name
    # as long as possible) rather than jumping straight to dropping it
    # entirely, which used to lose e.g. a sunglasses model number ("SL M95")
    # or a bag's own line name ("Flamenco") even though only a throwaway
    # word like "Oversized" or "Medium" needed to go.
    # Color is tried before dropping it, but not at any cost: a long brand
    # name plus a long category name (e.g. "Saint Laurent" + "ショルダーバ
    # ッグ・ポシェット") can leave no room for any descriptor at all
    # alongside color, even though color is already captured as its own
    # structured field on BUYMA (not just this text) — so dropping color
    # here to keep the descriptor (e.g. "モノグラム") loses less real
    # information than dropping the descriptor to keep color would.
    non_empty_descriptor_candidates = [candidate for candidate in descriptor_candidates if candidate]
    stages = []
    for with_features in (2, 1, 0):
        # Every non-empty descriptor length is tried with color first
        # (longest to shortest) before color is dropped at all — trimming
        # the descriptor down to its shortest meaningful form is preferred
        # over losing color, but keeping *some* descriptor (even just a
        # model code or line name) still wins over keeping color once the
        # descriptor would otherwise be lost entirely.
        for descriptor_text in non_empty_descriptor_candidates:
            stages.append((descriptor_text, with_features, True))
        for descriptor_text in non_empty_descriptor_candidates:
            stages.append((descriptor_text, with_features, False))
        stages.append(("", with_features, True))
    stages.append(("", 0, False))
    for descriptor_text, with_features, with_color in stages:
        title = build(descriptor_text=descriptor_text, with_features=with_features, with_color=with_color)
        if _buyma_title_length(title) <= 60:
            return title
    raise CandidatePreparationError(f"Generated BUYMA title exceeds 60 characters: {title}")


def _descriptor_fit_candidates(descriptor: str) -> list[str]:
    """Progressively shorter versions of a descriptor, most complete first.

    Already-translated size words (e.g. "ミディアム" from "Medium") are
    dropped before anything else: they're pure magnitude info, while the
    remaining words are usually the actual product-line/model name buyers
    search by (confirmed live: LOEWE's "Medium Flamenco" needs "Flamenco"
    kept over "Medium" when both don't fit; Saint Laurent's "SL M95
    Oversized Cat-Eye" needs the "SL M95" model code kept over the rest).
    """
    if not descriptor:
        return [""]
    words = descriptor.split(" ")
    size_word_values = set(_SIZE_WORD_TRANSLATIONS.values())
    core_words = [word for word in words if word not in size_word_values]

    candidates = [" ".join(words)]
    if core_words != words:
        candidates.append(" ".join(core_words))
    for cut in range(len(core_words) - 1, 0, -1):
        candidates.append(" ".join(core_words[:cut]))
    candidates.append("")

    seen: set[str] = set()
    unique_candidates = []
    for candidate in candidates:
        if candidate not in seen:
            seen.add(candidate)
            unique_candidates.append(candidate)
    return unique_candidates


def _buyma_title_length(text: str) -> int:
    """BUYMA's own 商品名 limit is "全角30文字・半角60文字以内" — full-width
    (Japanese) characters count as 2, half-width (Roman/digits) count as 1,
    both capped by the same 60 budget. A plain len() check undercounts any
    title mixing Japanese and English (confirmed live: a 46-character title
    with both scripts was rejected by BUYMA's own save endpoint with a 422
    despite being well under 60 by character count alone).
    """
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in text)


def _model_descriptor(source_name: str, product_type: str, matched_feature_keywords: list[str], brand: str) -> str:
    """Pull out a product's own model/size words (e.g. "Medium Flamenco" from
    "Brown Medium Flamenco Bag") once its color and category are already
    known, so recognizable product-line names aren't dropped from the title.

    Model names (proper nouns, e.g. "Flamenco", "Amazona") are kept in their
    original Roman-letter form — there's no translation API in this
    pipeline, and guessing a katakana transliteration risks being wrong in a
    way plain English wouldn't be. Common size words are translated via a
    small, stable, hand-maintained list instead of guessed.
    """
    remaining = source_name
    # Some source names repeat the brand and a gender possessive inline
    # (e.g. "Kenzo Men's Seigaiha Straight Leg Jeans"); left in, these would
    # duplicate the brand already leading the title (confirmed live:
    # "Kenzo ... Kenzo Men's Seigaiha Straight Leg デニム・ジーパン").
    if brand:
        # Some source names repeat the brand within their own title
        # (confirmed live: "Saint Laurent Saint Laurent SL 549 Mens
        # Rectangle Sunglasses"), so every occurrence is stripped, not just
        # the first.
        matched = True
        while matched:
            remaining, matched = _strip_keyword(remaining, brand)
    for possessive in (
        "MEN'S", "WOMEN'S", "MAN'S", "WOMAN'S",
        "MEN’S", "WOMEN’S", "MAN’S", "WOMAN’S",  # curly apostrophe
        "MENS", "WOMENS",
    ):
        remaining, _ = _strip_keyword(remaining, possessive)
    # Strip whichever color keyword is positioned earliest in source_name,
    # matching classify_color()'s own "earliest occurrence wins" rule —
    # picking a match by _COLOR_RULES's declaration order instead (e.g.
    # always preferring "brown" over "khaki") could strip a different color
    # word than the one actually used, leaving the real one behind
    # (confirmed live: "Khaki and brown gingham jacket" is classified
    # "khaki", but rule order would have stripped "brown" instead).
    best_index: int | None = None
    best_keyword: str | None = None
    for keywords, _ in _COLOR_RULES:
        for keyword in keywords:
            match = re.search(rf"\b{re.escape(keyword)}(?![A-Za-z])", remaining, re.IGNORECASE)
            if match is not None and (best_index is None or match.start() < best_index):
                best_index = match.start()
                best_keyword = keyword
    if best_keyword is not None:
        remaining, _ = _strip_keyword(remaining, best_keyword)
    # Any other color keyword left in the name (e.g. the "white" in "Grey
    # and white Replica Sneakers", once "Grey" above already won as the
    # primary classified color) is a secondary color mention that would
    # otherwise leak into the descriptor as a confusing, redundant color
    # word sitting next to the real one — stripped here too, unlike
    # best_keyword above this isn't limited to a single match.
    for keywords, _ in _COLOR_RULES:
        for keyword in keywords:
            remaining, _ = _strip_keyword(remaining, keyword)
    # Every _PRODUCT_RULES keyword (not just the one that decided
    # product_type) is generic category vocabulary, redundant once the
    # category itself is shown as product_type — e.g. a "Shearling Jacket"
    # classifies as ムートンコート via SHEARLING, but "Jacket" is left
    # dangling unless JACKET (from a different rule) is stripped too.
    # Plural forms ("Trainers", "Sandals") are allowed here to mirror
    # classify_product()'s own optional trailing "S", and every matching
    # keyword is stripped rather than stopping at the first hit, since a
    # name can repeat more than one from the same rule (e.g. "Tote Bag").
    for keywords, *_ in _PRODUCT_RULES:
        for keyword in keywords:
            remaining, _ = _strip_keyword(remaining, keyword, allow_plural=True)
    # Also strip whatever _title()'s own fabric/style keyword scan already
    # translated into `features` (e.g. "Logo", "Cotton"), so it isn't
    # duplicated here in its untranslated form.
    for keyword in matched_feature_keywords:
        remaining, _ = _strip_keyword(remaining, keyword)
        # The feature scan above matches a bare keyword as a substring (e.g.
        # "STRIPE" inside "STRIPED"), but _strip_keyword requires a real
        # word boundary and so leaves the adjectival "-D"/"-ED" form behind
        # untranslated, duplicating the feature already added to the title
        # (confirmed live: "ストライプ striped Ami de Coeur シャツ"). Also
        # strip that inflected form here.
        suffixed = keyword + ("D" if keyword.endswith("E") else "ED")
        remaining, _ = _strip_keyword(remaining, suffixed)
    remaining = " ".join(remaining.split())
    if not remaining:
        return ""
    words = []
    for word in remaining.split(" "):
        # A stripped keyword can leave stray punctuation glued to its
        # neighbor (e.g. "T-Shirts, 3-Pack" -> ", 3-Pack" once "T-Shirts"
        # is removed); trimmed here rather than preserved as junk. "/" is
        # included since slash-joined multi-color names (e.g. "Pearl/Abyss/
        # Scarlet checked shirt") leave a bare "//" behind once every color
        # word between the slashes is stripped (confirmed live: "BOTTEGA
        # VENETA マルチカラー // シャツ").
        cleaned = word.strip(",-.:;/")
        if not cleaned or cleaned.upper() in _DESCRIPTOR_STOPWORDS:
            continue
        translated = _SIZE_WORD_TRANSLATIONS.get(cleaned.upper()) or _DESCRIPTOR_WORD_TRANSLATIONS.get(cleaned.upper())
        words.append(translated or _strip_diacritics(cleaned))
    return " ".join(words)


def _strip_diacritics(word: str) -> str:
    """Flatten accented Latin letters (from Italian/French source names,
    e.g. "LAVALLIÈRE", "DÉLAVÉ") to plain ASCII.

    BUYMA's own 商品名 save endpoint rejects accented characters outright
    (confirmed live: a 422 "商品名に不正な文字「É」が含まれています" for an
    otherwise-valid title, and separately "商品名に不正な文字「œ」が含まれて
    います" for "Cœur" in an AMI PARIS "Ami de Cœur" title), so any leftover
    word carrying one would fail to save rather than just look slightly off.
    Ligatures like œ/æ aren't decomposed by NFKD (they're distinct letters,
    not a base letter plus a combining mark), so they're expanded by hand
    before normalization.

    Now also called on whole descriptions (mixed Japanese/English), where
    NFKD decomposes voiced/semi-voiced katakana (e.g. "ボ" -> "ホ" + a
    combining sound mark, U+3099/U+309A) exactly like it decomposes an
    accented Latin letter — stripping combining marks indiscriminately would
    silently corrupt those kana (confirmed: "ボタン" -> "ホタン") since they
    carry a real combining mark, not a diacritic to discard. Those two
    combining marks are excluded from the strip.
    Trademark symbols (®/™/©) are dropped here too, for the same reason:
    confirmed live as a title-save rejection on a leftover "Vibram®" word
    (BUYMA's error banner: "商品名に不正な文字「®」が含まれています") — the
    same symbol also breaks the description field, so handling it once here
    covers both instead of duplicating the replacement in two places.
    """
    word = word.replace("œ", "oe").replace("Œ", "OE").replace("æ", "ae").replace("Æ", "AE")
    word = word.replace("®", "").replace("™", "").replace("©", "")
    normalized = unicodedata.normalize("NFKD", word)
    japanese_sound_marks = {"゙", "゚"}
    stripped = "".join(
        ch for ch in normalized if ch in japanese_sound_marks or not unicodedata.combining(ch)
    )
    # Recompose kept-back kana + sound-mark pairs (e.g. "ホ" + "゙") into
    # their normal precomposed form ("ボ") rather than leaving BUYMA a
    # decomposed string that merely renders the same.
    return unicodedata.normalize("NFC", stripped)


# Connector words left behind once the color/category/feature words around
# them are stripped out (e.g. "CAMICIA IN COTONE" -> "IN" after "CAMICIA"
# and "COTONE" are both removed elsewhere); dropped so they don't show up
# as meaningless leftovers in the title.
_DESCRIPTOR_STOPWORDS = {
    "IN", "WITH", "AND", "OF", "FOR", "A", "THE",
    "DI", "CON", "DA", "PER", "E", "IL", "LA", "LO", "GLI", "LE", "UN", "UNA",
}


# Generic material/construction words with one standard, unambiguous
# katakana form (confirmed with the seller) — distinct from
# _SIZE_WORD_TRANSLATIONS, whose entries are also treated as the first
# thing dropped when a title runs long; these describe the actual item and
# should stay even under space pressure. Brand-specific line/motif names
# (Andiamo, Marmont, Tabi, Cassandre, Compass, ...) are deliberately left
# untranslated as proper nouns.
_DESCRIPTOR_WORD_TRANSLATIONS = {
    "HORSEBIT": "ホースビット", "MONOGRAM": "モノグラム", "SUEDE": "スエード",
    "CANVAS": "キャンバス", "CHAIN": "チェーン", "CROCHET": "クロシェ",
    "RUBBER": "ラバー", "TWILL": "ツイル", "LACE": "レース", "ZIP": "ジップ",
    "CREWNECK": "クルーネック", "PUZZLE": "パズル", "FOLD": "フォールド",
    "FEATHERLIGHT": "フェザーライト", "AMAZONA": "アマゾナ", "FLAMENCO": "フラメンコ",
    "BALLET": "バレット", "RUNNER": "ランナー", "EDGE": "エッジ",
    "SATIN": "サテン", "VINTAGE": "ヴィンテージ", "WIDE-LEG": "ワイドレッグ",
    "PATCHWORK": "パッチワーク", "MIDI": "ミディ", "FADED": "フェード",
    "CHECK": "チェック", "GRADIENT": "グラデーション", "VISCOSE": "ビスコース",
    "LOOSE": "ルーズ", "DRAWSTRING": "ドローストリング", "DRAWSTRINGS": "ドローストリング",
    "WASHED": "ウォッシュ", "STONEWASHED": "ストーンウォッシュ", "LIGHT": "ライト",
    "CONTRASTING": "コントラスト", "VIRGIN": "バージン",
}


def _strip_keyword(text: str, keyword: str, *, allow_plural: bool = False) -> tuple[str, bool]:
    plural_suffix = "S?" if allow_plural else ""
    match = re.search(rf"\b{re.escape(keyword)}{plural_suffix}(?![A-Za-z])", text, re.IGNORECASE)
    if not match:
        return text, False
    start, end = match.start(), match.end()
    # Hyphenated compounds glue directly onto the matched word (e.g.
    # "Cotton-Blend", "Logo-Print"); consuming the hyphen too avoids
    # leaving a dangling "-Blend"/"-Print" behind in the title.
    if end < len(text) and text[end] == "-":
        end += 1
    elif start > 0 and text[start - 1] == "-":
        start -= 1
    return (text[:start] + text[end:]).strip(), True


_SIZE_WORD_TRANSLATIONS = {
    "MICRO": "マイクロ", "NANO": "ナノ", "MINI": "ミニ",
    "SMALL": "スモール", "MEDIUM": "ミディアム", "LARGE": "ラージ",
    "OVERSIZED": "オーバーサイズ", "OVERSIZE": "オーバーサイズ",
}


def _description(product: Product, product_type: str, *, translated_details: str | None = None) -> str:
    details = translated_details if translated_details else _clean_source_description(product.description)
    lines = [
        f"{product.brand}の{product_type}です。",
        "",
        "【商品詳細】",
        details,
        "",
        "海外正規取扱店から買い付ける新品・正規品です。",
        "在庫は常に変動するため、ご注文前に在庫確認のお問い合わせをお願いいたします。",
    ]
    result = "\n".join(lines)
    if len(result) > 3000:
        raise CandidatePreparationError(f"Generated BUYMA description exceeds 3000 characters: {product.sku}")
    return result


def _clean_source_description(value: str) -> str:
    text = value.strip().lstrip("'").strip()
    # BUYMA's own 商品コメント field rejects "•" outright (confirmed live:
    # a 422-equivalent on-page error, "商品コメントに不正な文字「•」が含ま
    # れています", for a thedoublef.com description using it as a bullet
    # separator with no surrounding whitespace, e.g. "suede• Color: White•
    # ..."); converted to the same newline-plus-nakaguro bullet style
    # already used for " - " below, rather than just stripped, so each
    # point stays readable on its own line.
    text = re.sub(r"\s*•\s*", "\n・", text)
    text = re.sub(r"\s+-\s+", "\n・", text)
    # A leading "- " at the very start of the text (no preceding whitespace
    # for the "\s+-\s+" pass above to anchor on) is the same bullet
    # separator style, just at position 0 — without this, a description
    # like "- 100% Cotton - Made in Italy" left its first bullet's own "- "
    # prefix in place instead of becoming "・", so it no longer looked like
    # a bullet line to the lead-sentence handling below (confirmed by a
    # regression this introduced: the whole "- 100% Cotton" fragment was
    # then treated as the free-form lead sentence and dropped outright).
    text = re.sub(r"^-\s+", "・", text)
    # BUYMA's 商品コメント field rejects accented Latin letters and
    # trademark symbols (®/™/©) the same way its 商品名 field does
    # (confirmed live: "商品コメントに不正な文字「é」が含まれています" for
    # an unmatched bullet like "Crochet Ami de Coeur appliqué" passed
    # through untranslated, and separately for "®" in a raw
    # "BioBasedLeather®" mention); _strip_diacritics() already handles both
    # for titles, so it's reused here for the whole description rather than
    # duplicating the same replacement table. NFKD-based, so it only
    # touches Latin letters and leaves Japanese text untouched. Applied
    # *before* the bullet-dictionary lookup below, not after:
    # _ENGLISH_BULLET_TRANSLATIONS keys are already accent/symbol-free (e.g.
    # "crochet ami de coeur applique", "gore-tex membrane"), so a
    # still-accented "appliqué" or still-registered "GORE-TEX® membrane"
    # would silently miss the dictionary if stripped afterward instead.
    text = _strip_diacritics(text)
    split_lines = text.split("\n")
    lines = [
        _translate_english_bullet_line(line, allow_partial_word_swap=index > 0)
        for index, line in enumerate(split_lines)
    ]
    # The free-form lead sentence (no bullet marker, always the first line)
    # is deliberately not covered by the exact-match bullet dictionary
    # above — its phrasing is different on every product, so a dictionary
    # can't scale to it the way it does for short, repeated bullet phrases.
    # Confirmed live across the whole collected corpus: it's overwhelmingly
    # boilerplate ("{Product} by {Brand} in {material}"/"{Brand} {product}
    # in {material}") that only restates the brand and product type
    # _description() already states in its own auto-generated header line
    # — so if it's still raw English after the translation pass above (no
    # Japanese characters at all), it's dropped rather than left as broken
    # English text a buyer can't read. A bullet line lower down is never
    # dropped this way even if untranslated, since those often carry
    # genuinely unique detail (e.g. "Adjustable strap for a comfortable
    # fit") that isn't restated anywhere else.
    # Only drop it when there is other real content left afterward — some
    # sources (e.g. a single free-form paragraph with no "•"/" - " bullet
    # markers at all) put their ENTIRE description in this one line, and
    # dropping it unconditionally left nothing behind at all, which
    # _description() then backfilled with the generic "check the source
    # page" placeholder below — a materially worse result than just
    # leaving the untranslated paragraph in place (confirmed live: a
    # Bottega Veneta cross-body bag's whole description was one prose
    # paragraph, no bullets, and ended up completely empty this way).
    if (
        lines
        and not lines[0].startswith("・")
        and not _contains_japanese(lines[0])
        and any(l.strip() for l in lines[1:])
    ):
        lines = lines[1:]
        while lines and not lines[0].strip():
            lines = lines[1:]
    text = "\n".join(lines)
    text = re.sub(r"[ \t]{2,}", " ", text).strip(" ,;\n")
    return text or "素材・仕様の詳細は仕入先商品ページをご確認ください。"


def _contains_japanese(text: str) -> bool:
    return any("぀" <= ch <= "ヿ" or "一" <= ch <= "鿿" for ch in text)


# thedoublef.com's raw product descriptions are frequently written in plain
# English (not Italian), so the keyword replacements above — which only
# target Italian boilerplate — leave most of the body untranslated. These
# bullet points are short, self-contained phrases (unlike the free-form
# lead sentence), so translating them via a curated exact-match dictionary
# is safe; anything not in the dictionary is left in English rather than
# word-substituted in place, since partial substitution inside a phrase
# tends to produce broken, half-English/half-Japanese text that reads worse
# than leaving it untranslated. Built from the ~170 most frequent bullet
# phrases observed across a 282-item TheDoubleF collection sample.
_ENGLISH_BULLET_TRANSLATIONS = {
    "lace-up closure": "レースアップ留め",
    "front lace-up closure": "フロントレースアップ留め",
    "lace-up fastening": "レースアップ留め",
    "button and zip closure": "ボタン&ジップ留め",
    "front zip and button closure": "フロントジップ&ボタン留め",
    "zip and button closure": "ジップ&ボタン留め",
    "concealed zip and button closure": "隠しジップ&ボタン留め",
    "concealed side zip closure": "隠しサイドジップ留め",
    "side zip closure": "サイドジップ留め",
    "hook closure": "フック留め",
    "front button closure": "フロントボタン留め",
    "button fastening": "ボタン留め",
    "front button fastening": "フロントボタン留め",
    "snap-button closure": "スナップボタン留め",
    "button closure": "ボタン留め",
    "zip closure": "ジップ留め",
    "top zip closure": "トップジップ留め",
    "two-way zip closure": "両方向ジップ留め",
    "turn-lock closure": "ターンロック留め",
    "round toe": "ラウンドトゥ",
    "rubber sole": "ラバーソール",
    "glossy intrecciato leather upper": "光沢のあるイントレチャートレザーアッパー",
    "studded metal detailing": "スタッズメタル装飾",
    "beech wood platform sole": "ビーチウッドプラットフォームソール",
    "beechwood platform": "ビーチウッドプラットフォーム",
    # Added from a second, much larger frequency pass across the whole
    # collected corpus (~1600 packages), same rationale as the original
    # ~170-phrase sample this dictionary started from.
    "made in china": "中国製", "made in vietnam": "ベトナム製",
    "made in portugal": "ポルトガル製", "made in italy": "イタリア製",
    "brass hardware": "真鍮金具", "distressed effect": "ダメージ加工",
    "antique gold-tone hardware": "アンティークゴールドトーン金具",
    "removable mirror with tone-on-tone embossed balenciaga logo": "取り外し可能なミラー（バレンシアガロゴのトーンオントーンエンボス加工）",
    "two hand-braided handles with waxed cord": "ワックスコードのハンドブレイド持ち手2本",
    "adjustable and removable shoulder strap with shoulder pad": "取り外し可能な肩パッド付き調節可能ショルダーストラップ",
    "padded upper": "パデッドアッパー", "low heel": "ローヒール",
    "large front pocket": "大きめのフロントポケット", "white laces": "白い靴紐",
    "slip-on style": "スリッポンスタイル", "elasticated waist": "ウエストゴム仕様",
    "thong sandal design": "トングサンダルデザイン", "side lace detail": "サイドレースディテール",
    "logo lettering on the sides": "サイドにロゴレタリング",
    "front zip fastening": "フロントジップ留め",
    "100% calfskin": "カーフスキン100%", "100% linen": "リネン100%",
    "100% virgin wool": "バージンウール100%",
    "smooth leather with intreccio motif": "スムースレザー、イントレチオモチーフ",
    "adjustable strap for a comfortable fit": "快適な着用感の調節可能ストラップ",
    "contrasting interior": "コントラストの内側",
    "one open internal pocket": "内側にオープンポケット1つ",
    "intrecciato piccolo woven detailing": "イントレチャート・ピッコロ織り加工",
    "shoulder strap with knot detail": "ノットディテールのショルダーストラップ",
    "metal hardware with brass finish": "真鍮仕上げのメタル金具",
    "zip closure with leather zip pull": "レザージップ引き手のジップ留め",
    "adjustable tubular leather shoulder strap with sliding knots": "スライド式ノット付き調節可能チューブラーレザーショルダーストラップ",
    "deep v-neck": "ディープVネック", "fringed edges": "フリンジ縁", "straight cut": "ストレートカット",
    "a-line silhouette": "Aラインシルエット", "two handles": "持ち手2本",
    "leather zipper pull": "レザージップ引き手", "antique gold-tone metal hardware": "アンティークゴールドトーン金具",
    "hand-braided top handles with waxed cord": "ワックスコードのハンドブレイドトップハンドル",
    "shiny silver-tone hardware": "光沢シルバートーン金具", "rotating hinges": "回転式ヒンジ",
    "adjustable nose pads": "調節可能ノーズパッド", "frame not suitable for prescription lenses": "度付きレンズ非対応フレーム",
    "one back welt pocket with button": "ボタン付きバックウェルトポケット1つ",
    "two flat pockets on the back": "バックにフラットポケット2つ", "cork-covered sole": "コルク張りソール",
    "heel pull tab": "ヒールプルタブ", "logo lettering on the back": "バックにロゴレタリング",
    "single top handle": "シングルトップハンドル", "side snap buttons": "サイドスナップボタン",
    "hood without drawstring": "ドローストリングなしフード", "soft shoulders": "ソフトショルダー",
    "made in sri lanka": "スリランカ製", "100% brass": "真鍮100%", "metal rivet accents": "メタルリベットアクセント",
    "left chest pocket with embroidered logo": "刺繍ロゴ付き左胸ポケット",
    "engraved balenciaga buttons": "刻印入りバレンシアガボタン",
    "brown rubber sole": "ブラウンラバーソール",
    "flat rubber sole": "フラットラバーソール",
    "leather sole": "レザーソール",
    "size printed on the toe": "トゥにサイズ表記",
    "white logo stitching on the back": "バックにホワイトのロゴステッチ",
    "signature four stitches on the back": "バックにシグネチャーのFour Stitches",
    "four stitches logo on the back": "バックにFour Stitchesロゴ",
    "four stitches detail on the back": "バックにFour Stitchesディテール",
    "four stitches on the back": "バックにFour Stitches",
    "four stitches on both sides": "両側にFour Stitches",
    "signature white four stitches on the back": "バックにシグネチャーのホワイトFour Stitches",
    "iconic four stitches": "アイコニックなFour Stitches",
    "iconic four stitches on the back": "バックにアイコニックなFour Stitches",
    "stitch line logo on the back": "バックにStitch Lineロゴ",
    "white stitching on the back": "バックにホワイトステッチ",
    "rear logo stitching": "バックにロゴステッチ",
    "logo tongue": "タンにロゴ",
    "embossed numeric logo inside": "内側にエンボス加工のナンバーロゴ",
    "numeric logo visible inside": "内側にナンバーロゴ",
    "ami de coeur logo on the chest": "胸元にAmi de Coeurロゴ",
    "ami de coeur embroidery on the chest": "胸元にAmi de Coeur刺繍",
    "ami de cœur embroidery on the chest": "胸元にAmi de Coeur刺繍",
    "contrasting ami de cœur embroidery on the chest": "胸元にコントラストのAmi de Coeur刺繍",
    "contrasting ami de cœur logo embroidery on the chest": "胸元にコントラストのAmi de Coeurロゴ刺繍",
    "contrasting ami de coeur logo embroidery on the chest": "胸元にコントラストのAmi de Coeurロゴ刺繍",
    "ami de coeur logo embroidery on the chest": "胸元にAmi de Coeurロゴ刺繍",
    "tone-on-tone ami embroidery at the back neckline": "バックネックラインにトーンオントーンのAmi刺繍",
    "contrasting ami de coeur logo intarsia on the chest": "胸元にコントラストのAmi de Coeurロゴインターシャ",
    "chest patch pocket with ami de coeur logo embroidery": "Ami de Coeurロゴ刺繍入りの胸パッチポケット",
    "one patch pocket on the chest with ami de coeur logo embroidery": "Ami de Coeurロゴ刺繍入りの胸パッチポケット1つ",
    "back logo patch": "バックにロゴパッチ",
    "logo label on the front": "フロントにロゴラベル",
    "rear logo lettering on the sole": "ソールのバックにロゴレタリング",
    "logo lettering on the tongue": "タンにロゴレタリング",
    "logo embossed on the tongue": "タンにエンボスロゴ",
    "back pull tab": "バックにプルタブ",
    "rear pull tab": "バックにプルタブ",
    "pull tab on the heel and tongue": "ヒールとタンにプルタブ",
    "track logo embossed on the back of the heel": "ヒールバックにエンボスのtrackロゴ",
    "bb logo embossed on the front of the sole": "ソールフロントにエンボスのBBロゴ",
    "balenciaga logo printed on the outer side": "外側にバレンシアガロゴプリント",
    "balenciaga logo printed on the front": "フロントにバレンシアガロゴプリント",
    "contrasting logo lettering on the front": "フロントにコントラストのロゴレタリング",
    "lettering logo printed on the front": "フロントにロゴレタリングプリント",
    "contrasting lettering logo print on the front": "フロントにコントラストのロゴレタリングプリント",
    "printed mail motif": "メールモチーフプリント",
    "bodies motif printed on the front": "フロントにBodiesモチーフプリント",
    "embroidered bumper stickers motif on the front and back": "フロント&バックにバンパーステッカーモチーフ刺繍",
    "reflective-effect motif": "反射効果モチーフ",
    "3b sports icon rubber motif on each side": "両サイドに3Bスポーツアイコンのラバーモチーフ",
    "chest pockets": "胸ポケット",
    "two side pockets": "サイドポケット2つ",
    "side pockets": "サイドポケット",
    "two flap pockets on the front": "フロントにフラップポケット2つ",
    "two rear welt pockets": "バックにウェルトポケット2つ",
    "classic five-pocket design": "クラシックな5ポケットデザイン",
    "five-pocket design": "5ポケットデザイン",
    "five classic pockets": "クラシックなポケット5つ",
    "classic five pockets": "クラシックなポケット5つ",
    "multiple internal card slots": "内側に複数のカードスロット",
    "four card slots": "カードスロット4つ",
    "five card slots": "カードスロット5つ",
    "eight card slots": "カードスロット8つ",
    "one bill compartment": "紙幣入れ1つ",
    "one banknote compartment": "紙幣入れ1つ",
    "one receipt compartment": "レシート入れ1つ",
    "one main compartment": "メインコンパートメント1つ",
    "one internal zip pocket": "内側にジップポケット1つ",
    "zip coin pocket": "ジップ式コインポケット",
    "zipped coin pocket": "ジップ式コインポケット",
    "top zip pocket": "トップジップポケット",
    "front zip pocket": "フロントジップポケット",
    "one front kangaroo pocket": "フロントにカンガルーポケット1つ",
    "2 slanted front pockets": "フロントに斜めポケット2つ",
    "two front slash pockets": "フロントにスラッシュポケット2つ",
    "2 flap pockets": "フラップポケット2つ",
    "crew neck": "クルーネック",
    "ribbed crew neck": "リブ仕立てのクルーネック",
    "ribbed crewneck": "リブ仕立てのクルーネック",
    "v-neck": "Vネック",
    "high neck": "ハイネック",
    "classic collar": "クラシックカラー",
    "shirt collar": "シャツカラー",
    "bowling collar": "ボウリングカラー",
    "button-down collar": "ボタンダウンカラー",
    "classic lapels": "クラシックラペル",
    "long sleeves": "長袖",
    "short sleeves": "半袖",
    "sleeveless": "ノースリーブ",
    "dropped shoulders": "ドロップショルダー",
    "short sleeves with dropped shoulders": "ドロップショルダーの半袖",
    "long sleeves with dropped shoulders": "ドロップショルダーの長袖",
    "long sleeves with buttoned cuffs": "ボタン付き袖口の長袖",
    "long sleeves with soft shoulders": "ソフトショルダーの長袖",
    "wide short sleeves": "ワイドな半袖",
    "buttoned cuffs": "ボタン付き袖口",
    "ribbed cuffs and hem": "リブ仕立ての袖口と裾",
    "elasticated cuffs": "ゴム仕立ての袖口",
    "elasticated cuffs and hem": "ゴム仕立ての袖口と裾",
    "adjustable shoulder strap": "アジャスタブルショルダーストラップ",
    "adjustable and removable shoulder strap with shoulder reinforcement": "アジャスタブル&取り外し可能なショルダーストラップ(肩当て付き)",
    "adjustable strap with buckle": "バックル付きアジャスタブルストラップ",
    "wide leather shoulder strap for shoulder carry": "肩掛け用ワイドレザーショルダーストラップ",
    "straight hem": "ストレートヘム",
    "curved hem": "カーブヘム",
    "rounded hem": "ラウンドヘム",
    "regular fit": "レギュラーフィット",
    "loose fit": "ルーズフィット",
    "oversized fit": "オーバーサイズフィット",
    "classic fit": "クラシックフィット",
    "slim fit": "スリムフィット",
    "medium fit": "ミディアムフィット",
    "wide leg": "ワイドレッグ",
    "flared leg": "フレアレッグ",
    "mid-rise waist": "ミッドライズウエスト",
    "elasticated waistband": "ゴム仕立てのウエストバンド",
    "elasticated waistband with drawstring and front zip": "ドローストリング&フロントジップ付きゴム仕立てウエストバンド",
    "side slits": "サイドスリット",
    "worn effect": "ウォッシュ加工",
    "wrinkled-effect design": "シワ加工デザイン",
    "distressed finish": "ダメージ加工",
    "reflective trims": "リフレクター素材のトリム",
    "chino style": "チノスタイル",
    "belt loops": "ベルトループ",
    "five belt loops": "ベルトループ5つ",
    "striped pattern": "ストライプ柄",
    "ribbed trims": "リブ仕立てのトリム",
    "drawstring hood": "ドローストリングフード",
    "hood with drawstring": "ドローストリング付きフード",
    "cotton canvas lining": "コットンキャンバスのライニング",
    "brass-finish hardware": "真鍮仕上げの金具",
    "antique silver-tone finishes": "アンティークシルバートーンの仕上げ",
    "sleek profile": "スリムなシルエット",
    "leather tassel zip pull": "レザータッセルのジップ引き手",
    "front buttons": "フロントボタン",
    "adjustable drawstring hem": "ドローストリング調整可能な裾",
}

# Second, larger batch added after a 282-item TheDoubleF collection round
# surfaced hundreds more distinct bullet phrases than the first sample covered;
# merged into the dict above rather than kept separate since there's no
# behavioral difference between the two batches.
_ENGLISH_BULLET_TRANSLATIONS.update({
    "1 back pocket with button": "バックにボタン付きポケット1つ",
    "1 back welt pocket with button": "バックにボタン付きウェルトポケット1つ",
    "1 chest pocket": "胸ポケット1つ",
    "1 internal bill compartment": "内側に紙幣入れ1つ",
    "16 credit card slots": "カードスロット16個",
    "2 internal vertical zip pockets": "内側に縦型ジップポケット2つ",
    "2 slanted zip pockets": "斜めジップポケット2つ",
    "2 slanted zipped pockets": "斜めジップポケット2つ",
    "2 welt pockets with buttons on back": "バックにボタン付きウェルトポケット2つ",
    "20 mm curve": "20mmカーブ",
    "3b sports icon motif embroidered on the tongue": "タンに3Bスポーツアイコンモチーフ刺繍",
    "4 belt loops": "ベルトループ4つ",
    "4 internal receipt slots": "内側にレシート入れ4つ",
    "5 belt loops": "ベルトループ5つ",
    "5 holes": "穴5つ",
    "6 internal card slots": "内側にカードスロット6つ",
    "8 belt loops": "ベルトループ8つ",
    "adjustable buttoning at the waist": "ウエストはボタンで調整可能",
    "adjustable closure": "アジャスタブル留め",
    "adjustable drawstring hood": "ドローストリングで調整可能なフード",
    "adjustable leather neck closure": "レザーのネック留めで調整可能",
    "adjustable rear strap with press stud": "プレススタッド付きアジャスタブルバックストラップ",
    "adjustable side buckle tabs at the hem": "裾にアジャスタブルなサイドバックルタブ",
    "adjustable size": "サイズ調整可能",
    "aged silver-tone metal components": "エイジド加工のシルバートーン金具",
    "aged silver-tone metal hardware": "エイジド加工のシルバートーン金具",
    "ami de coeur charm": "Ami de Coeurチャーム",
    "ami de coeur intarsia on the chest": "胸元にAmi de Coeurインターシャ",
    "ami de coeur logo at the hem": "裾にAmi de Coeurロゴ",
    "ami de coeur logo embroidered on the chest": "胸元にAmi de Coeurロゴ刺繍",
    "ami de coeur logo on the tongue and side": "タンとサイドにAmi de Coeurロゴ",
    "ami de coeur logo-shaped pendant": "Ami de Coeurロゴ型ペンダント",
    "antique silver-effect metal hardware": "アンティークシルバー加工の金具",
    "antique silver-tone hardware": "アンティークシルバートーンの金具",
    "antique silver-tone hardware with interlocked bb oval logo": "アンティークシルバートーンの金具、インターロックBBオーバルロゴ付き",
    "arena lambskin with charm": "アリーナラムスキン、チャーム付き",
    "asymmetric front zip closure": "アシンメトリーなフロントジップ留め",
    "back flap pockets": "バックにフラップポケット",
    "back hook closure": "バックフック留め",
    "back logo patch with distressed effect": "バックにダメージ加工のロゴパッチ",
    "back vent": "バックベント",
    "back welt pocket with button": "バックにボタン付きウェルトポケット",
    "back zip closure": "バックジップ留め",
    "balenciaga back embroidery on the chest and back": "胸元とバックにバレンシアガの刺繍",
    "balenciaga leather logo patch on the back": "バックにバレンシアガのレザーロゴパッチ",
    "balenciaga logo embossed on the back of the heel": "ヒールバックにエンボスのバレンシアガロゴ",
    "balenciaga logo embossed on the tongue": "タンにエンボスのバレンシアガロゴ",
    "balenciaga logo engraved on the buckle": "バックルにバレンシアガロゴの刻印",
    "balenciaga logo on the front and on the back": "フロントとバックにバレンシアガロゴ",
    "balenciaga logo on the toe edge": "トゥの縁にバレンシアガロゴ",
    "balenciaga rubber logo on the outer side": "外側にバレンシアガのラバーロゴ",
    "balenciaga-engraved buttons": "バレンシアガの刻印入りボタン",
    "balenciaga-engraved jeans buttons": "バレンシアガの刻印入りデニムボタン",
    "barefoot effect": "素足のような履き心地",
    "bb laurel embroidery on the chest": "胸元にBBローレル刺繍",
    "behind the heel": "ヒール裏に表記",
    "belted waist": "ベルト付きウエスト",
    "black outsole with injected rubber holes": "穴あきラバー注入のブラックアウトソール",
    "bodies motif printed on the chest": "胸元にBodiesモチーフプリント",
    "bold tie-dye print on the front, back and sleeves": "フロント・バック・袖に大胆なタイダイプリント",
    "boxy cut": "ボクシーカット",
    "breathable mesh lining": "通気性のあるメッシュライニング",
    "buckle strap": "バックルストラップ",
    "bumper stickers motif": "バンパーステッカーモチーフ",
    "button fly": "ボタンフライ",
    "buttons engraved with balenciaga": "バレンシアガの刻印入りボタン",
    "can be attached to a bag or used as a keychain": "バッグに取り付けたりキーチェーンとしても使用可能",
    "can be worn crossbody or on the shoulder": "クロスボディまたはショルダーで着用可能",
    "cargo design": "カーゴデザイン",
    "cargo pockets": "カーゴポケット",
    "central section with numeric logo inside": "内側中央にナンバーロゴ",
    "check pattern": "チェック柄",
    "chest flap pockets": "胸元にフラップポケット",
    "chest patch pocket with embroidered logo": "刺繍ロゴ入りの胸パッチポケット",
    "chest patch pocket with transparent tape detail": "透明テープディテールの胸パッチポケット",
    "chest pocket with embroidered logo": "刺繍ロゴ入りの胸ポケット",
    "chunky treaded rubber sole": "ボリュームのあるトレッドラバーソール",
    "classic cut": "クラシックカット",
    "classic five-pocket design with contrasting insert": "コントラストインサート付きクラシックな5ポケットデザイン",
    "classic lapel": "クラシックラペル",
    "classic lapel with removable shirt collar with buttons": "クラシックラペル、ボタン付き取り外し可能なシャツカラー",
    "classic shirt collar": "クラシックなシャツカラー",
    "clean collarless silhouette": "襟なしのすっきりとしたシルエット",
    "cocoon-style model with elongated back": "バックが長めのコクーンシルエット",
    "collar and cuffs": "襟と袖口",
    "concealed button closure": "隠しボタン留め",
    "concealed button fly": "隠しボタンフライ",
    "concealed front button fastening": "隠しフロントボタン留め",
    "concealed front closure with 1 visible button on the collar": "隠しフロント留め、襟に見えるボタン1つ",
    "concealed zip and snap button closure": "隠しジップ&スナップボタン留め",
    "concealed zip and snap-button closure": "隠しジップ&スナップボタン留め",
    "concealed zip fly": "隠しジップフライ",
    "contrast lacing": "コントラストのレース編み",
    "contrast logo lettering": "コントラストのロゴレタリング",
    "contrast logo lettering on the front": "フロントにコントラストのロゴレタリング",
    "contrast piping detail": "コントラストのパイピングディテール",
    "contrast stitching": "コントラストのステッチ",
    "contrast trims": "コントラストのトリム",
    "contrast yokes": "コントラストのヨーク",
    "contrasting ami de coeur embroidery on the chest": "胸元にコントラストのAmi de Coeur刺繍",
    "contrasting ami de coeur logo on the chest": "胸元にコントラストのAmi de Coeurロゴ",
    "contrasting ami paris patch on the chest": "胸元にコントラストのAMI PARISパッチ",
    "contrasting black and white sole": "コントラストのブラック&ホワイトソール",
    "contrasting criss-cross laces on the upper": "アッパーにコントラストのクロスレース",
    "contrasting inverted logo lettering on the chest": "胸元にコントラストの反転ロゴレタリング",
    "contrasting logo print on the front": "フロントにコントラストのロゴプリント",
    "contrasting logo printed on the outer side": "外側にコントラストのロゴプリント",
    "contrasting loop sports icon motif embroidered on the front and back": "フロント&バックにコントラストのループスポーツアイコンモチーフ刺繍",
    "contrasting multicolor logo print on the front": "フロントにコントラストのマルチカラーロゴプリント",
    "contrasting orange lining": "コントラストのオレンジライニング",
    "contrasting stitching": "コントラストのステッチ",
    "convertible collar": "コンバーチブルカラー",
    "creases may be visible on the upper": "アッパーにシワが見える場合あり",
    "credit card slots": "カードスロット",
    "crewneck": "クルーネック",
    "crewneck design": "クルーネックデザイン",
    "crinkled-effect leg": "クリンクル加工のレッグ",
    "crochet ami de coeur applique": "クロシェ仕立てのAmi de Coeurアップリケ",
    "crochet ami de coeur applique on the chest": "胸元にクロシェ仕立てのAmi de Coeurアップリケ",
    "crochet ami de coeur patch on the chest": "胸元にクロシェ仕立てのAmi de Coeurパッチ",
    "crocheted ami de coeur patch": "クロシェ仕立てのAmi de Coeurパッチ",
    "cropped cut": "クロップドカット",
    "cropped fit": "クロップドフィット",
    "cuffs with 4 buttons": "袖口にボタン4つ",
    "cuffs with buttons": "ボタン付き袖口",
    "cup shoulder construction for a rounded silhouette": "丸みのあるシルエットのカップショルダー仕立て",
    "curved knee design": "ひざにカーブデザイン",
    "curved top": "カーブトップ",
    "curved waist": "カーブウエスト",
    "curved waist with belt loops": "ベルトループ付きカーブウエスト",
    "cut-out detail at the waist": "ウエストにカットアウトディテール",
    "cut-out waist": "カットアウトウエスト",
    "cylindrical block heel": "円柱型ブロックヒール",
    "cylindrical heel": "円柱型ヒール",
    "d-rings and metal rivet details": "Dリングとメタルリベットディテール",
    "dark-dyed finish with worn-in fading effect": "ダークダイ仕上げ、着古したようなフェード加工",
    "deep v neckline with raw-cut finish": "生地断ちのディープVネック",
    "diagonal side welt pockets": "斜めのサイドウェルトポケット",
    "distressed details": "ダメージ加工ディテール",
    "distressed effect finish": "ダメージ加工仕上げ",
    "distressed ripped design on the front": "フロントにダメージ&リップ加工",
    "distressed-effect balenciaga logo lettering embroidered on the back": "バックにダメージ加工のバレンシアガロゴレタリング刺繍",
    "distressed-effect design": "ダメージ加工デザイン",
    "distressed-effect details": "ダメージ加工ディテール",
    "double knotted hiking-style laces": "ハイキングスタイルの二重結びレース",
    "double laces tied in hiking style": "ハイキングスタイルで結んだ二重レース",
    "double laces tied using a traditional hiking method": "伝統的なハイキング結びの二重レース",
    "double zip fastening": "ダブルジップ留め",
    "double-breasted front with six buttons": "ボタン6つのダブルブレストフロント",
    "double-ended gemini snap-hook closure engraved with logo": "ロゴ刻印入り両端スナップフック(Gemini)留め",
    "double-knotted laces inspired by traditional hiking style": "伝統的なハイキングスタイルにインスパイアされた二重結びレース",
    "double-slider zip closure": "ダブルスライダージップ留め",
    "draped construction": "ドレープ仕立て",
    "drawstring closure": "ドローストリング留め",
    "drawstring waist": "ドローストリングウエスト",
    "dry jersey": "ドライジャージー",
    "dry jersey fabric": "ドライジャージー素材",
    "dry wool gabardine": "ドライウールギャバジン",
    "due to the manufacturing process": "製造工程による特性",
    "dust degrade": "経年による色あせ",
    "dynamic sole design, more pronounced at the back for enhanced comfort": "快適性を高めるバックが際立つダイナミックなソールデザイン",
    "elastic geometric side panels": "伸縮性のあるジオメトリックサイドパネル",
    "elastic insert at the back": "バックに伸縮素材のインサート",
    "elasticated geometric side panels": "ゴム仕立てのジオメトリックサイドパネル",
    "elasticated mid-rise waist": "ゴム仕立てのミッドライズウエスト",
    "elasticated waistband with drawstring": "ドローストリング付きゴム仕立てウエストバンド",
    "elasticated waistband with logo": "ロゴ入りゴム仕立てウエストバンド",
    "embossed balenciaga logo with silver foil finish on the front": "フロントにシルバー箔仕上げのエンボスバレンシアガロゴ",
    "embossed lettering logo on the outer side": "外側にエンボスのレタリングロゴ",
    "embossed logo inside": "内側にエンボスロゴ",
    "embossed logo on the back of the sole": "ソールバックにエンボスロゴ",
    "embossed logo on the sole": "ソールにエンボスロゴ",
    "embossed rick owens logo on the front": "フロントにエンボスのリックオウエンスロゴ",
    "embroidered loop sports icon motif on the chest": "胸元にループスポーツアイコンモチーフ刺繍",
    "embroidered maison margiela reverse logo on the chest": "胸元にメゾン マルジェラの反転ロゴ刺繍",
    "embroidery on the back": "バックに刺繍",
    "engraved bb and balenciaga logos": "BB&バレンシアガロゴの刻印",
    "engraved bb logo on the zipper pull": "ジッププラーにBBロゴの刻印",
    "engraved lettering logo": "レタリングロゴの刻印",
    "envelope-style inner pocket": "封筒型インナーポケット",
    "ergonomic sole with no memory technology": "ノーメモリーテクノロジーの人間工学的ソール",
    "exposed front zip closure": "外側に見えるフロントジップ留め",
    "extended crotch for a relaxed fit through hips and thighs": "ヒップ&サイのゆとりを持たせた深めのクロッチ",
    "extra-long tongue": "エクストラロングタン",
    "faded checks pattern with soft shading": "ソフトなシェーディングのフェードチェック柄",
    "faded wash": "フェードウォッシュ",
    "fitted cuffs": "フィットする袖口",
    "fitted cuffs and hem": "フィットする袖口と裾",
    "fitted cuffs and waist": "フィットする袖口とウエスト",
    "fitted, below-the-knee length": "膝下丈のフィットしたシルエット",
    "five belt holes": "ベルトホール5つ",
    "five-pocket style": "5ポケットスタイル",
    "flap coin pocket with snap-button closure": "スナップボタン留めのフラップコインポケット",
    "flap pockets": "フラップポケット",
    "four brass feet": "真鍮製の脚部金具4つ",
    "four brass feet and lambskin nappa lining": "真鍮製の脚部金具4つ、ラムスキンナッパライニング",
    "four card slots embellished with numeric logo": "ナンバーロゴ入りカードスロット4つ",
    "four side snap buttons": "サイドにスナップボタン4つ",
    "four stitches detail": "Four Stitchesディテール",
    "four stitches logo on one side": "片側にFour Stitchesロゴ",
    "frayed cut-out slits": "フレイ加工のカットアウトスリット",
    "front button fastening and buttoned cuffs": "フロントボタン留め、ボタン付き袖口",
    "front closure": "フロント留め",
    "front closure with 6 buttons": "ボタン6つのフロント留め",
    "front closure with flat buttons": "平型ボタンのフロント留め",
    "front kangaroo pocket": "フロントにカンガルーポケット",
    "front logo embroidery": "フロントにロゴ刺繍",
    "front logo print": "フロントにロゴプリント",
    "front patch pockets": "フロントにパッチポケット",
    "front pleats": "フロントプリーツ",
    "front pleats and pressed crease": "フロントプリーツとプレスクリース",
    "front snap button closure": "フロントスナップボタン留め",
    "front zip and snap-button fastening": "フロントジップ&スナップボタン留め",
    "front zip closure": "フロントジップ留め",
    "front zip closure with classic collar": "フロントジップ留め、クラシックカラー",
    "front zip closure with double pull tabs": "フロントジップ留め、ダブルプルタブ付き",
    "front zip pocket with knotted leather puller": "レザーの結び目プラー付きフロントジップポケット",
    "front zip pockets and flap pocket": "フロントジップポケットとフラップポケット",
    "front zipped pocket": "フロントジップポケット",
    "full-length hems": "フルレングスの裾",
    "full-length wide leg": "フルレングスのワイドレッグ",
    "full-length zip closure": "フルレングスのジップ留め",
    "fully lined": "フルライニング仕様",
    "fully lined interior with two internal zip pockets": "フルライニングの内側にジップポケット2つ",
    "funnel neck": "ファンネルネック",
    "gently flared skirt for ease of movement": "動きやすいゆるやかなフレアスカート",
    "graffiti laces": "グラフィティ柄のレース",
    "grey leather balenciaga logo patch on the back": "バックにグレーレザーのバレンシアガロゴパッチ",
    "hand airbrushed finish for a shaded look": "陰影を出すハンドエアブラシ仕上げ",
    "hand-sprayed gradient finish that makes each pair unique": "1点ごとに異なるハンドスプレーのグラデーション仕上げ",
    "heel loop": "ヒールループ",
    "hidden button closure with belt loops": "ベルトループ付き隠しボタン留め",
    "hidden front closure": "隠しフロント留め",
    "hidden zip closure with snap button": "スナップボタン付き隠しジップ留め",
    "hidden zip pocket on the left forearm": "左前腕に隠しジップポケット",
    "high collar": "ハイカラー",
    "high neck with double front zip closure": "ハイネック、ダブルフロントジップ留め",
    "high waist": "ハイウエスト",
    "high-rise waist": "ハイライズウエスト",
    "high-rise waist with belt loops": "ベルトループ付きハイライズウエスト",
    "hip-length": "ヒップ丈",
    "hip-length with a straight fit": "ストレートフィットのヒップ丈",
    "hood and high neck": "フードとハイネック",
    "hooded design with high collar": "ハイカラーのフード付きデザイン",
    "hybrid construction with tailored jacket layered over a shirt": "シャツにテーラードジャケットを重ねたハイブリッド仕立て",
    "hybrid design combining a polo and a long-sleeve shirt": "ポロシャツと長袖シャツを組み合わせたハイブリッドデザイン",
    "iconic four stitches at the back": "バックにアイコニックなFour Stitches",
    "iconic four stitches on the back of the neck": "バックネックにアイコニックなFour Stitches",
    "iconic four stitches on the front": "フロントにアイコニックなFour Stitches",
    "iconic split toe": "アイコニックなスプリットトゥ",
    "iconic tabi split toe": "アイコニックなタビ(足袋)スプリットトゥ",
    "iconic white maison margiela stitching on the back": "バックにアイコニックなメゾン マルジェラのホワイトステッチ",
    "iconic white stitching at the back": "バックにアイコニックなホワイトステッチ",
    "inner-side closure": "内側留め",
    "inspired by 1960s track spike shoes with vintage finish": "1960年代のトラックスパイクシューズにインスパイア、ヴィンテージ仕上げ",
    "internal bill compartments": "内側に紙幣入れ",
    "internal zip pocket": "内側にジップポケット",
    "inverted logo print on the front": "フロントに反転ロゴプリント",
    "iridescent, light-catching textured effect": "光を受けて輝くイリデセントな質感",
    "jacquard logo lettering": "ジャカードのロゴレタリング",
    "jacron logo patch on back": "バックにジャクロンのロゴパッチ",
    "lace-up boot design": "レースアップブーツデザイン",
    "lace-up ties on the upper inspired by ballet slippers": "バレエシューズにインスパイアされたアッパーのレースアップ紐",
    "lace-up upper with 4 eyelets": "アイレット4つのレースアップアッパー",
    "lace-up with 6 eyelets": "アイレット6つのレースアップ",
    "lapel collar": "ラペルカラー",
    "large front pocket and side snap buttons": "大きめのフロントポケットとサイドスナップボタン",
    "large hood with drawstring": "ドローストリング付きの大きめフード",
    "laurel classic motif embroidered on the chest": "胸元にローレルクラシックモチーフ刺繍",
    "layered design with contrasting hood": "コントラストのフード付きレイヤードデザイン",
    "layered hem with trompe l'oeil effect": "トロンプルイユ効果のレイヤードヘム",
    "leather insole": "レザー中敷き",
    "leather jacron patch with logo on the back": "バックにロゴ入りレザージャクロンパッチ",
    "leather sole with anti-slip insert": "滑り止めインサート付きレザーソール",
    "leather tag with logo": "ロゴ入りレザータグ",
    "left chest pocket with embroidered balenciaga logo": "左胸ポケットにバレンシアガロゴ刺繍",
    "lettering logo on the back of the sole": "ソールバックにレタリングロゴ",
    "lettering logo on the front": "フロントにレタリングロゴ",
    "lettering logo on the tongue": "タンにレタリングロゴ",
    "lettering logo printed on the outer side and embossed on the tongue": "外側にレタリングロゴプリント、タンにエンボス",
    "lobster clasp": "ロブスタークラスプ",
    "lobster clasp and rings with embossed logo lettering": "エンボスロゴレタリング入りロブスタークラスプ&リング",
    "lobster clasp with engraved lettering logo": "刻印ロゴレタリング入りロブスタークラスプ",
    "logo embossed on the upper": "アッパーにエンボスロゴ",
    "logo lettering patch on both sleeves": "両袖にロゴレタリングパッチ",
    "logo lettering patch on the sleeve": "袖にロゴレタリングパッチ",
    "logo on front and back": "フロント&バックにロゴ",
    "logo on the side and tongue": "サイドとタンにロゴ",
    "logo print on the front": "フロントにロゴプリント",
    "logo print on the upper part": "アッパー部分にロゴプリント",
    "logo prints on the chest and back": "胸元とバックにロゴプリント",
    "logo tape detail on the back": "バックにロゴテープディテール",
    "logo-engraved buttons": "ロゴ刻印入りボタン",
    "long raglan sleeves": "長袖のラグランスリーブ",
    "long sleeves with adjustable cuffs": "調整可能な袖口の長袖",
    "long sleeves with button cuffs": "ボタン付き袖口の長袖",
    "long sleeves with horizontal detailing": "横型ディテールの長袖",
    "long sleeves with ribbed cuffs": "リブ仕立ての袖口の長袖",
    "long sleeves with zip cuffs": "ジップ付き袖口の長袖",
    "long sleeves with zipped utility pocket on the sleeve": "袖にジップ付きユーティリティポケットのある長袖",
    "long sleeves, one with a zip pocket": "長袖、片方にジップポケット",
    "long straight sleeves": "長めのストレートスリーブ",
    "longer back hem": "バックの裾が長め",
    "loop sports icon embroidery on left leg": "左脚にループスポーツアイコン刺繍",
    "loop sports icon embroidery on the left chest": "左胸元にループスポーツアイコン刺繍",
    "loop sports icon motif": "ループスポーツアイコンモチーフ",
    "loose fit with dropped shoulders and long sleeves": "ドロップショルダーの長袖、ルーズフィット",
    "low cylindrical heel": "低めの円柱型ヒール",
    "made of": "素材：",
    "magnetic closure": "マグネット留め",
    "main compartment and internal zip pocket": "メインコンパートメントと内側ジップポケット",
    "maison’s four stitches on the back": "バックにメゾンのFour Stitches",
    "masking tape motif on the front and back": "フロント&バックにマスキングテープモチーフ",
    "matte black intertwined bb logo on the front": "フロントにマットブラックのインターツインBBロゴ",
    "maxi skirt silhouette": "マキシスカートシルエット",
    "mesh lining": "メッシュライニング",
    "metal tip with engraved logo": "ロゴ刻印入りメタルチップ",
    "metallic bb logo on the upper": "アッパーにメタリックBBロゴ",
    "mid-rise with belt loops": "ベルトループ付きミッドライズ",
    "midi length": "ミディ丈",
    "mini length": "ミニ丈",
    "multicolor logo print on the side": "サイドにマルチカラーロゴプリント",
    "natural rubber sole": "天然ラバーソール",
    "notch lapel with snap buttons and shoulder epaulettes": "ノッチラペル、スナップボタンとショルダーエポレット付き",
    "numeric logo print inside": "内側にナンバーロゴプリント",
    "one airpods pro 3 earphones case on the front": "フロントにAirPods Pro 3ケース収納",
    "one back button pocket": "バックにボタン付きポケット1つ",
    "one buttoned back pocket": "バックにボタン付きポケット1つ",
    "one card holder on the front": "フロントにカードホルダー1つ",
    "one central pocket": "中央にポケット1つ",
    "one chest patch pocket": "胸パッチポケット1つ",
    "one chest patch pocket with ami de coeur logo": "Ami de Coeurロゴ入り胸パッチポケット1つ",
    "one chest welt pocket": "胸ウェルトポケット1つ",
    "one flap pocket on each side": "両サイドにフラップポケット",
    "one front flap pocket with snap button": "スナップボタン付きフロントフラップポケット1つ",
    "one handle and removable shoulder strap": "ハンドル1つと取り外し可能なショルダーストラップ",
    "one internal zip pocket and two rear flat pockets": "内側にジップポケット1つ、バックにフラットポケット2つ",
    "one kangaroo pocket on the chest": "胸元にカンガルーポケット1つ",
    "one kangaroo pocket on the front": "フロントにカンガルーポケット1つ",
    "one main banknote compartment": "メイン紙幣入れ1つ",
    "one patch chest pocket with ami de coeur logo": "Ami de Coeurロゴ入り胸パッチポケット1つ",
    "one patch pocket on the chest with logo tag": "ロゴタグ付き胸パッチポケット1つ",
    "one snap hook": "スナップフック1つ",
    "one top handle": "トップハンドル1つ",
    "one welt pocket on the chest": "胸元にウェルトポケット1つ",
    "one with logo patch": "片方にロゴパッチ",
    "open back": "オープンバック",
    "open bowling collar": "オープンボウリングカラー",
    "open front without fastening": "留め具のないオープンフロント",
    "open toe": "オープントゥ",
    "opening revealing two internal tongues": "開けると内側にタンが2つ見える仕様",
    "oversize fit": "オーバーサイズフィット",
    "oversized fit (for a regular fit it is recommended to choose one size smaller)": "オーバーサイズフィット(通常のフィット感をご希望の場合は1サイズ下をおすすめします)",
    "padded back with pointed profile": "先端がとがったパディング入りバック",
    "padded interior for enhanced comfort": "快適性を高めるパディング入り内側",
    "paint-like spot detailing": "ペイントのようなスポットディテール",
    "painter's shirt motif": "ペインターシャツモチーフ",
    "panel detailing": "パネルディテール",
    "paper jacron patch on the back with “ami alexandre mattiussi” lettering": "バックに「AMI ALEXANDRE MATTIUSSI」レタリング入りペーパージャクロンパッチ",
    "paris thunderstorm print on the front": "フロントにパリの雷雨プリント",
    "paris-inspired charms": "パリにインスパイアされたチャーム",
    "patch chest pocket with tone-on-tone ami de coeur logo": "トーンオントーンのAmi de Coeurロゴ入り胸パッチポケット",
    "patch pockets on chest": "胸元にパッチポケット",
    "peak lapels": "ピークドラペル",
    "piped details on sides": "サイドにパイピングディテール",
    "plain knit construction": "プレーンニット仕立て",
    "point collar": "ポインテッドカラー",
    "pointed collar": "ポインテッドカラー",
    "polyamide lining": "ポリアミドライニング",
    "pressed crease": "プレスクリース",
    "pressed crease along the legs": "レッグにプレスクリース",
    "pressed creases on the front and back": "フロント&バックにプレスクリース",
    "printed logo inside": "内側にロゴプリント",
    "printed logo lettering on the front": "フロントにロゴレタリングプリント",
    "printed surface with all-over sequins finish": "オールオーバーのスパンコール仕上げプリント",
    "pull tabs at the heel and tongue": "ヒールとタンにプルタブ",
    "pull tabs on the heel and tongue": "ヒールとタンにプルタブ",
    "raised logo on the back of the sole": "ソールバックに立体ロゴ",
    "raw-cut edge": "生地断ちの縁",
    "rear rope lace fastening": "バックにロープレース留め",
    "rear welt pockets": "バックにウェルトポケット",
    "receipt compartment": "レシート入れ",
    "recycled-material sole": "リサイクル素材のソール",
    "red ami de coeur embroidery on the chest": "胸元にレッドのAmi de Coeur刺繍",
    "regular waist": "レギュラーウエスト",
    "relaxed fit": "リラックスフィット",
    "removable cloche cles with two split rings": "取り外し可能なクロシェキー、割りリング2つ付き",
    "removable hand-braided top handle with waxed cord": "ワックスコードの手編みトップハンドル(取り外し可能)",
    "removable key holder with double spiral ring": "ダブルスパイラルリング付き取り外し可能なキーホルダー",
    "removable matte black metal b logo on the upper": "アッパーに取り外し可能なマットブラックメタルBロゴ",
    "removable shearling collar layered over a shirt collar": "シャツカラーに重ねた取り外し可能なシアリングカラー",
    "removable shoulder strap": "取り外し可能なショルダーストラップ",
    "reversible model": "リバーシブルモデル",
    "ribbed collar": "リブ仕立ての襟",
    "ribbed collar, cuffs and hem": "リブ仕立ての襟・袖口・裾",
    "ribbed crew neck and cuffs": "リブ仕立てのクルーネックと袖口",
    "ribbed design": "リブデザイン",
    "ribbed hem and cuffs": "リブ仕立ての裾と袖口",
    "ribbed knit trims": "リブニットのトリム",
    "ribbed turtleneck, cuffs and hem": "リブ仕立てのタートルネック・袖口・裾",
    "ring and lobster clasp in silver-tone finish": "シルバートーン仕上げのリング&ロブスタークラスプ",
    "rope lace fastening at the back": "バックにロープレース留め",
    "round neckline": "ラウンドネックライン",
    "round neckline with layered-effect front panel": "レイヤード効果のフロントパネル付きラウンドネックライン",
    "round split toe": "ラウンドスプリットトゥ",
    "round tabi toe": "ラウンドタビ(足袋)トゥ",
    "round toe with tabi split": "タビ(足袋)スプリット入りラウンドトゥ",
    "rounded hem and back slit": "ラウンドヘムとバックスリット",
    "rounded toe": "ラウンドトゥ",
    "rubber combat sole with embossed logo lettering on the front and back": "フロント&バックにエンボスロゴレタリング入りラバーコンバットソール",
    "rubber logo on outer side": "外側にラバーロゴ",
    "rubber platform sole": "ラバープラットフォームソール",
    "rubber sole with notched square heel": "ノッチ入りスクエアヒールのラバーソール",
    "rubber sole with serrated block heel": "セレーション入りブロックヒールのラバーソール",
    "rubber sole with serrated edge": "セレーション入りエッジのラバーソール",
    "salon de couture motif printed on the front and back": "フロント&バックにサロン・ド・クチュールモチーフプリント",
    "satin brass-tone metal details": "サテン仕上げの真鍮トーン金具ディテール",
    "semi-sheer inserts": "セミシアーなインサート",
    "semi-shiny palladium hardware": "セミシャインのパラジウム金具",
    "shirt collar and soft shoulders": "シャツカラーとソフトショルダー",
    "short sleeves with turned-up cuffs": "折り返し袖口の半袖",
    "side cargo pockets": "サイドにカーゴポケット",
    "side distressed rips with worn-effect fabric": "サイドにダメージ加工のリップ、ウォッシュ加工素材",
    "side pockets with long leather ties": "長めのレザータイ付きサイドポケット",
    "side slash pockets and rear welt pockets with flap": "サイドスラッシュポケットとバックにフラップ付きウェルトポケット",
    "side zip pockets with eyelets": "アイレット付きサイドジップポケット",
    "signature contrast stitching on the back": "バックにシグネチャーのコントラストステッチ",
    "signature replica panelled construction": "シグネチャーのReplicaパネル仕立て",
    "signature tabi split toe": "シグネチャーのタビ(足袋)スプリットトゥ",
    "signature white four stitches detail on the back": "バックにシグネチャーのホワイトFour Stitchesディテール",
    "silver-tone metal logo on the front": "フロントにシルバートーンのメタルロゴ",
    "single-breasted closure with 2 buttons and shirt closure with 7 mother-of-pearl buttons": "ボタン2つのシングルブレスト留め、マザーオブパールボタン7つのシャツ留め",
    "six belt loops": "ベルトループ6つ",
    "size embossed on the back of the heel": "ヒールバックにエンボスのサイズ表記",
    "size embossed on the toe": "トゥにエンボスのサイズ表記",
    "size embossed on the toe and behind the heel": "トゥとヒール裏にエンボスのサイズ表記",
    "size embossed on the toe and heel": "トゥとヒールにエンボスのサイズ表記",
    "size embossed on the upper and heel back": "アッパーとヒールバックにエンボスのサイズ表記",
    "size lettering on the toe": "トゥにサイズレタリング",
    "size on the toe": "トゥにサイズ表記",
    "size on the toe and back": "トゥとバックにサイズ表記",
    "sleeves with 4 buttons": "袖にボタン4つ",
    "sleeves with four buttons": "袖にボタン4つ",
    "slip-on design": "スリッポンデザイン",
    "small gingham check pattern with tonal gradient effect": "トーンのグラデーション効果のある小さめギンガムチェック柄",
    "snap button closure": "スナップボタン留め",
    "snap-button cuffs": "スナップボタンの袖口",
    "sports icon logo loop on the tongue and heel": "タンとヒールにスポーツアイコンロゴループ",
    "spray-painted treatment with high-gloss finish": "ハイグロス仕上げのスプレーペイント加工",
    "square elongated toe": "細長いスクエアトゥ",
    "square toe": "スクエアトゥ",
    "stitched ami de coeur logo on the chest": "胸元にステッチのAmi de Coeurロゴ",
    "straight tailored leg": "テーラードのストレートレッグ",
    "straight-leg cut": "ストレートレッグカット",
    "straight-leg silhouette": "ストレートレッグシルエット",
    "structured shoulders": "構築的なショルダー",
    "studded sole with engraved numbering": "刻印ナンバー入りスタッズソール",
    "suede calfskin and cotton canvas": "スエードカーフスキン&コットンキャンバス",
    "super bleach treatment for a faded effect": "フェード効果のスーパーブリーチ加工",
    "tabi split-toe design": "タビ(足袋)スプリットトゥデザイン",
    "tape detail on the back": "バックにテープディテール",
    "the address motif printed on the front": "フロントに住所モチーフプリント",
    "the door motif printed on the front": "フロントにドアモチーフプリント",
    "thermoformed insole": "熱成形インソール",
    "thick geometric sole with extended angled heel": "角度付きヒールを延長したボリュームのあるジオメトリックソール",
    "thick lug rubber sole": "厚手のラグラバーソール",
    "three front zip pockets": "フロントにジップポケット3つ",
    "tonal embossed balenciaga logo on the back": "バックにトーンオントーンのエンボスバレンシアガロゴ",
    "tone-on-tone ami de coeur embroidery on the chest": "胸元にトーンオントーンのAmi de Coeur刺繍",
    "tone-on-tone ami de coeur logo on the chest": "胸元にトーンオントーンのAmi de Coeurロゴ",
    "tone-on-tone ami embroidery under the neckline on the back": "バックネックライン下にトーンオントーンのAmi刺繍",
    "tone-on-tone embossed balenciaga logo on the back": "バックにトーンオントーンのエンボスバレンシアガロゴ",
    "tone-on-tone embossed sports icon logo loop on the outer side of the sole": "ソール外側にトーンオントーンのエンボススポーツアイコンロゴループ",
    "tone-on-tone embroidered balenciaga logo on the front": "フロントにトーンオントーンのバレンシアガロゴ刺繍",
    "tone-on-tone leather loop": "トーンオントーンのレザーループ",
    "tone-on-tone stitching": "トーンオントーンのステッチ",
    "tone-on-tone yoke behind the knee": "ひざ裏にトーンオントーンのヨーク",
    "tongue with logo patch": "タンにロゴパッチ",
    "tongue with numeric logo": "タンにナンバーロゴ",
    "tpu and polyester": "TPU&ポリエステル",
    "transparent tape defining lace and straps": "レースとストラップを際立たせる透明テープ",
    "transparent tape detail on upper back": "バック上部に透明テープディテール",
    "trench-style lapels": "トレンチスタイルのラペル",
    "trompe-l’oeil front stitch detail creating the outline of a v-neck in a lighter contrasting tone": "明るいコントラストトーンでVネックの輪郭を描くトロンプルイユのフロントステッチディテール",
    "turtleneck": "タートルネック",
    "two applied cargo-style side pockets": "サイドにカーゴスタイルのポケット2つ",
    "two back welt pockets": "バックにウェルトポケット2つ",
    "two banknote compartments": "紙幣入れ2つ",
    "two bill compartments": "紙幣入れ2つ",
    "two chest flap pockets with button": "胸元にボタン付きフラップポケット2つ",
    "two chest patch pockets": "胸元にパッチポケット2つ",
    "two flap pockets with button": "ボタン付きフラップポケット2つ",
    "two flat pockets at the back": "バックにフラットポケット2つ",
    "two front flap pockets": "フロントにフラップポケット2つ",
    "two front pockets": "フロントポケット2つ",
    "two front zip pockets with knotted leather zipper pulls": "結び目レザージッププラー付きフロントジップポケット2つ",
    "two patch pockets on the chest": "胸元にパッチポケット2つ",
    "two pockets": "ポケット2つ",
    "two rear flap pockets": "バックにフラップポケット2つ",
    "two rear flap pockets with snap-button closure": "スナップボタン留めのバックフラップポケット2つ",
    "two receipt compartments": "レシート入れ2つ",
    "two side flap pockets": "サイドにフラップポケット2つ",
    "two side welt pockets": "サイドにウェルトポケット2つ",
    "two slanted front pockets": "フロントに斜めポケット2つ",
    "two slash pockets": "スラッシュポケット2つ",
    "two wide velcro straps across the foot": "足の甲に幅広マジックテープストラップ2本",
    "two zipped pockets": "ジップポケット2つ",
    "two-button placket in mother-of-pearl": "マザーオブパールボタン2つの前立て",
    "two-tone sole with “no memory” technology": "「ノーメモリー」テクノロジーのツートーンソール",
    "two-way zip fastening": "両方向ジップ留め",
    "two-way zip front closure": "両方向ジップのフロント留め",
    "ultra round toe": "ウルトララウンドトゥ",
    "ultra-articulated molded sole": "高い可動性を持つモールドソール",
    "ultra-lightweight": "ウルトラライトウェイト",
    "ultra-round toe": "ウルトララウンドトゥ",
    "unity logo embroidered on the back of the heel": "ヒールバックにUnityロゴ刺繍",
    "upper with laces and 6 eyelets": "レース&アイレット6つ付きアッパー",
    "v-neck with lace trims": "レーストリム付きVネック",
    "various colored bottle caps with logo": "ロゴ入りカラフルなボトルキャップ各種",
    "varsity mismatch embroidery on the back": "バックにバーシティミスマッチ刺繍",
    "vertical darts on the front": "フロントに縦型ダーツ",
    "vintage graphic print": "ヴィンテージグラフィックプリント",
    "vintage-effect details": "ヴィンテージ加工ディテール",
    "visible external seams": "外側に見えるシーム",
    "visible stitching": "見えるステッチ",
    "visible stitching with curved geometric front panels": "カーブしたジオメトリックフロントパネルの見えるステッチ",
    "visible tone-on-tone stitching": "トーンオントーンの見えるステッチ",
    "visible topstitching": "見えるトップステッチ",
    "waist darts for a structured, controlled fit at the waist and hips": "ウエスト&ヒップにフィットするダーツ仕立て",
    "waist with belt loops": "ベルトループ付きウエスト",
    "waist with v-detail at the back and transparent insert with tape-effect": "バックにVディテール、テープ効果の透明インサート付きウエスト",
    "washed crayon loop motif print on the front": "フロントにウォッシュ加工のクレヨンループモチーフプリント",
    "washed crayon loop motif printed on the front": "フロントにウォッシュ加工のクレヨンループモチーフプリント",
    "white contrast stitching": "ホワイトのコントラストステッチ",
    "white logo on the side": "サイドにホワイトロゴ",
    "white metal rivets and buttons in denim style": "デニムスタイルのホワイトメタルリベット&ボタン",
    "white paint splatters on the toe and sole": "トゥとソールにホワイトのペイントスプラッター",
    "white polo collar": "ホワイトのポロカラー",
    "white rubber toe cap": "ホワイトのラバートゥキャップ",
    "white stitch line on the back": "バックにホワイトのStitch Line",
    "wide cylindrical heel": "幅広の円柱型ヒール",
    "wide short sleeves, one with embroidered logo lettering": "幅広の半袖、片方にロゴレタリング刺繍",
    "wide stripe jersey": "太めのストライプジャージー",
    "wide striped pattern": "太めのストライプ柄",
    "wide, full-length straight-leg cut": "フルレングスのワイドストレートレッグカット",
    "wide-leg cut": "ワイドレッグカット",
    "worn-effect tag with engraved logo lettering on the outer sole": "アウトソールに刻印ロゴレタリング入りのウォッシュ加工タグ",
    "zip closure with knotted leather zipper pull": "結び目レザージッププラー付きジップ留め",
    "zip pocket for coins": "コイン用ジップポケット",
    "zip pocket on each side with knotted leather zipper pulls": "両サイドに結び目レザージッププラー付きジップポケット",
    "zip pocket on the sleeve": "袖にジップポケット",
    "zip pull with leather trim": "レザートリム付きジッププラー",
    "zipped coin purse with eiffel tower detail": "エッフェル塔ディテール付きジップコインパース",
})

# Third batch: a 300-item round2 selection pulled in Bottega Veneta,
# Loewe, Zimmermann, and Jil Sander/Saint Laurent/Moncler/Fear of
# God/Stone Island vocabulary the first two batches never saw
# (intrecciato, anagram, sunglasses/hardware terms especially).
_ENGLISH_BULLET_TRANSLATIONS.update({
    "20 mm heel": "ヒール高20mm",
    "45 mm oblique heel": "ヒール高45mmのオブリークヒール",
    "5 mm heel": "ヒール高5mm",
    "adjustable and removable shoulder strap": "アジャスタブル&取り外し可能なショルダーストラップ",
    "adjustable buckle shoulder strap": "バックル付きアジャスタブルショルダーストラップ",
    "adjustable button cuffs": "ボタンで調整可能な袖口",
    "adjustable chain at the center back with lobster clasp closure": "バック中央にロブスタークラスプ付きアジャスタブルチェーン",
    "adjustable hem": "アジャスタブルな裾",
    "adjustable shoulder strap with snap button": "スナップボタン付きアジャスタブルショルダーストラップ",
    "adjustable sliding shoulder strap": "スライド式アジャスタブルショルダーストラップ",
    "adjustable strap": "アジャスタブルストラップ",
    "adjustable strap with lettering logo": "レタリングロゴ付きアジャスタブルストラップ",
    "adjustable straps with bows": "リボン付きアジャスタブルストラップ",
    "adjustable tubular shoulder strap": "チューブ状のアジャスタブルショルダーストラップ",
    "adjustable tubular strap": "チューブ状のアジャスタブルストラップ",
    "adjustable waist belt": "アジャスタブルウエストベルト",
    "aerodynamic metal temples with knot details": "ノットディテール付きの空力的なメタルテンプル",
    "allover anagram pattern": "オールオーバーのアナグラム柄",
    "anagram embossed detail on the upper": "アッパーにエンボスのアナグラムディテール",
    "anagram embroidery applique on the back pocket": "バックポケットにアナグラム刺繍アップリケ",
    "anagram embroidery on the knee": "ひざにアナグラム刺繍",
    "anagram logo engraved on the flap": "フラップにアナグラムロゴの刻印",
    "architectural silhouette": "アーキテクチュラルなシルエット",
    "architectural silhouette with molded one-piece construction": "モールド一体成型のアーキテクチュラルなシルエット",
    "asymmetric round toe": "アシンメトリーなラウンドトゥ",
    "asymmetric toe": "アシンメトリーなトゥ",
    "asymmetric toe and lace-up fastening": "アシンメトリーなトゥ、レースアップ留め",
    "asymmetrical draped silhouette": "アシンメトリーなドレープシルエット",
    "asymmetrical rounded toe": "アシンメトリーなラウンドトゥ",
    "asymmetrical toe": "アシンメトリーなトゥ",
    "aviator shape": "アビエーターシェイプ",
    "aviator silhouette": "アビエーターシルエット",
    "back opening detail": "バックにオープンディテール",
    "beaded trim at the hem": "裾にビーズトリム",
    "beige pinecone intrecciato pattern": "ベージュのパインコーン柄イントレチャート",
    "bicolour calfskin with intrecciato piccolo weaving": "バイカラーのカーフスキン、イントレチャート・ピッコロ織り",
    "black elastic side inserts": "ブラックの伸縮性サイドインサート",
    "bobine shape with a refined contrast and slightly thick leather sole": "洗練されたコントラストのボビンシェイプ、やや厚めのレザーソール",
    "bottega veneta hinge plaque on the inside of the temple": "テンプル内側にボッテガ・ヴェネタのヒンジプラーク",
    "bottom only (top sold separately)": "ボトムのみ(トップは別売り)",
    "braided intrecciato motif on the upper": "アッパーに編み込みイントレチャートモチーフ",
    "brass-finish metal hardware": "真鍮仕上げのメタル金具",
    "brass-finish metal knot details": "真鍮仕上げのメタルノットディテール",
    "brushed calfskin with tone-on-tone hand-painted edges": "ブラッシュドカーフスキン、トーンオントーンのハンドペイントエッジ",
    "butterfly clasp": "バタフライクラスプ",
    "butterfly closure": "バタフライ留め",
    "button fastening and concealed zip closure": "ボタン留め、隠しジップ留め",
    "calfskin leather pull tab": "カーフスキンレザーのプルタブ",
    "calfskin leather sole with rubber insert": "ラバーインサート付きカーフスキンレザーソール",
    "calfskin lining": "カーフスキンライニング",
    "can be carried by hand or on the shoulder": "手持ち・肩掛けどちらも可能",
    "can be carried on the shoulder or by hand": "肩掛け・手持ちどちらも可能",
    "can be carried on the shoulder, crossbody or by hand": "肩掛け・クロスボディ・手持ちに対応",
    "can be worn on the shoulder, crossbody or carried by hand": "肩掛け・クロスボディ・手持ちに対応",
    "cannellato technique": "カンネラート技法",
    "cargo flap pockets with button fastening": "ボタン留めのカーゴフラップポケット",
    "cat-eye frame in eastman acetate renew with 27% recycled materials": "27%リサイクル素材のイーストマン・アセテートリニュー製キャットアイフレーム",
    "classic loafer construction": "クラシックなローファー仕立て",
    "classic or notched lapels": "クラシックまたはノッチドラペル",
    "click-in system for organizer pouch": "オーガナイザーポーチ用クリックイン式",
    "climbing-inspired silhouette": "クライミングシューズにインスパイアされたシルエット",
    "collar": "襟",
    "color-block design with multicolor graphic motifs created with loewe’s iconic intarsia technique": "ロエベのアイコニックなインターシャ技法によるマルチカラーグラフィックモチーフのカラーブロックデザイン",
    "concealed center-back zip closure": "バック中央に隠しジップ留め",
    "concealed front zip and button fastening": "隠しフロントジップ&ボタン留め",
    "concealed zip fastening": "隠しジップ留め",
    "contrasting leather interior": "コントラストのレザー内側",
    "convertible design: open tote": "コンバーチブルデザイン：オープントート",
    "crochet-covered buttons at the centre front": "フロント中央にクロシェ仕立てのボタン",
    "cubic shape with geometric lines": "ジオメトリックなラインのキューブ型",
    "cushioned insole": "クッション性のあるインソール",
    "d-ring on the left side": "左サイドにDリング",
    "deconstructed upper": "デコンストラクトされたアッパー",
    "deep v-neckline": "ディープVネックライン",
    "distinctive climbing-inspired silhouette with asymmetric toe": "アシンメトリーなトゥの特徴的なクライミングシューズシルエット",
    "distinctive climbing-shoe-inspired silhouette": "クライミングシューズにインスパイアされた特徴的なシルエット",
    "distinctive toe shape": "特徴的なトゥシェイプ",
    "double front zip pockets": "フロントにジップポケット2つ",
    "double handle": "ダブルハンドル",
    "double l embroidery on the front and embossed loewe logo leather and suede label on the back": "フロントにダブルL刺繍、バックにエンボスのロエベロゴ入りレザー&スエードラベル",
    "drawstring waist with cord locks at the ends": "端にコードロック付きドローストリングウエスト",
    "drawstring waist with cord stoppers at the ends": "端にコードストッパー付きドローストリングウエスト",
    "eastman acetate renew frame": "イーストマン・アセテートリニュー製フレーム",
    "eastman acetate renew frame made with 27% recycled materials": "27%リサイクル素材のイーストマン・アセテートリニュー製フレーム",
    "elasticated drawstring waist": "ゴム仕立てのドローストリングウエスト",
    "elongated waist insert": "縦長のウエストインサート",
    "emblematic knot detail": "象徴的なノットディテール",
    "embossed anagram motif all over": "オールオーバーにエンボスのアナグラムモチーフ",
    "embossed anagram motif on the side": "サイドにエンボスのアナグラムモチーフ",
    "embossed anagram motif on the tongue": "タンにエンボスのアナグラムモチーフ",
    "embossed double l": "エンボスのダブルL",
    "embossed double l and loewe lettering": "エンボスのダブルLとロエベレタリング",
    "embossed loewe leather patch on the back": "バックにエンボスのロエベレザーパッチ",
    "embossed loewe logo": "エンボスのロエベロゴ",
    "embossed loewe logo in gold or silver": "ゴールドまたはシルバーのエンボスロエベロゴ",
    "embossed loewe logo on the front": "フロントにエンボスのロエベロゴ",
    "embossed loewe motif on the back tongue": "バックタンにエンボスのロエベモチーフ",
    "embossed logo lettering": "エンボスのロゴレタリング",
    "engraved anagram logo on the flap": "フラップにアナグラムロゴの刻印",
    "engraved logo on the back": "バックにロゴの刻印",
    "extra padding": "追加パディング",
    "fin shape": "フィンシェイプ",
    "fitted at the waist": "ウエストにフィットするシルエット",
    "fitted ruched waist": "フィットするシャーリングウエスト",
    "fitted through the waist and bodice": "ウエスト&ボディスにフィットするシルエット",
    "fitted waist with flared skirt": "フィットするウエスト、フレアスカート",
    "fitted waist with gathering at the back": "フィットするウエスト、バックにギャザー",
    "fixed high waist with pleats": "固定式ハイウエスト、プリーツ付き",
    "flap pocket": "フラップポケット",
    "flap with magnetic button closure": "マグネットボタン留めのフラップ",
    "flared skirt": "フレアスカート",
    "flat tote with seamless handles": "シームレスハンドルのフラットトート",
    "flexible upper designed for maximum comfort": "快適性を追求したフレキシブルなアッパー",
    "floral print": "フローラルプリント",
    "flowing skirt": "フローイングスカート",
    "fluid silk jersey": "しなやかなシルクジャージー",
    "foldable geometric design": "折りたたみ可能なジオメトリックデザイン",
    "folded bag or compact zipped shape": "折りたたみバッグまたはコンパクトなジップ形状",
    "fortune cookie shape": "フォーチュンクッキーシェイプ",
    "four card slots and one central pocket": "カードスロット4つと中央ポケット1つ",
    "frame in eastman acetate renew with 27% recycled materials": "27%リサイクル素材のイーストマン・アセテートリニュー製フレーム",
    "front button closure with matching belt": "お揃いのベルト付きフロントボタン留め",
    "front buttons with gemstone centers": "中央にジェムストーンをあしらったフロントボタン",
    "front center buttons": "フロント中央にボタン",
    "front center slits": "フロント中央にスリット",
    "front flap pockets with button": "ボタン付きフロントフラップポケット",
    "front flap with metal knot closure in brass finish": "真鍮仕上げのメタルノット留めフロントフラップ",
    "front metal knot detail": "フロントにメタルノットディテール",
    "front zip and hook closure": "フロントジップ&フック留め",
    "front zip pockets": "フロントにジップポケット",
    "full-coverage bottoms": "フルカバレッジのボトムス",
    "fully lined garment": "フルライニング仕様",
    "gathered high neck": "ギャザー入りハイネック",
    "gathered seams at the ankle hems": "足首の裾にギャザーシーム",
    "gathered waist": "ギャザーウエスト",
    "gathering on the neckline and cuffs": "ネックラインと袖口にギャザー",
    "geometric lines with intrecciato craftsmanship": "イントレチャート技法によるジオメトリックなライン",
    "gold embossed logo lettering on the front": "フロントにゴールドのエンボスロゴレタリング",
    "gold-embossed loewe logo": "ゴールドのエンボスロエベロゴ",
    "gold-finish aviator frame": "ゴールド仕上げのアビエーターフレーム",
    "gold-finish details inspired by the intrecciato motif": "イントレチャートモチーフにインスパイアされたゴールド仕上げディテール",
    "gold-finish hardware": "ゴールド仕上げの金具",
    "gold-finish metal hardware": "ゴールド仕上げのメタル金具",
    "gold-tone aviator frame": "ゴールドトーンのアビエーターフレーム",
    "gold-tone finished temples": "ゴールドトーン仕上げのテンプル",
    "gold-tone hardware": "ゴールドトーンの金具",
    "gold-tone metal hardware": "ゴールドトーンのメタル金具",
    "golden suede lining": "ゴールドのスエードライニング",
    "gusseted construction": "マチ付き仕立て",
    "halterneck": "ホルターネック",
    "hand-braided leather top handle": "手編みのレザートップハンドル",
    "hand-brushed calf leather upper": "ハンドブラッシュ加工のカーフレザーアッパー",
    "handmade raffia embroidery": "ハンドメイドのラフィア刺繍",
    "height-adjustable handles for an asymmetrical design": "高さ調整可能なハンドル、アシンメトリーデザイン",
    "hidden magnet": "隠しマグネット",
    "hidden magnetic closure": "隠しマグネット留め",
    "hidden zip pocket on the left sleeve": "左袖に隠しジップポケット",
    "high neckline with gold bead trim": "ゴールドビーズトリム付きハイネックライン",
    "high waist with belt loops": "ベルトループ付きハイウエスト",
    "high-frequency molded construction": "高周波成型仕立て",
    "high-rise elasticated waist for a flexible fit": "柔軟なフィット感のゴム仕立てハイライズウエスト",
    "high-rise elasticated waistband": "ゴム仕立てのハイライズウエストバンド",
    "high-waisted long trousers": "ハイウエストのロングトラウザー",
    "iconic fortune cookie shape": "アイコニックなフォーチュンクッキーシェイプ",
    "iconic intrecciato weave over entire surface": "全体にアイコニックなイントレチャート織り",
    "iconic petal-shaped toe": "アイコニックな花びら型トゥ",
    "includes 3 socks in red, yellow and light blue": "レッド・イエロー・ライトブルーのソックス3足付き",
    "injected loewe rubber detail on the calfskin back tongue": "カーフスキンのバックタンにラバー注入のロエベディテール",
    "injected rubber": "ラバー注入",
    "injected rubber lettering logo on the outsole": "アウトソールにラバー注入のレタリングロゴ",
    "injected rubber loewe branding on the back tongue": "バックタンにラバー注入のロエベブランディング",
    "injected rubber sole with cut-out anagram logo": "カットアウトアナグラムロゴのラバー注入ソール",
    "injected tpu sole with loewe logo": "ロエベロゴ入りTPU注入ソール",
    "insole with embossed loewe logo": "エンボスのロエベロゴ入りインソール",
    "interior in lightweight calfskin": "軽量カーフスキンの内側",
    "internal compartment with one zip pocket and one open pocket": "内側にジップポケット1つとオープンポケット1つ",
    "internal flat pocket": "内側にフラットポケット",
    "internal patch pocket": "内側にパッチポケット",
    "internal pocket": "内側にポケット",
    "intrecciato craftsmanship in nappa leather": "ナッパレザーのイントレチャート技法",
    "intrecciato knit pattern": "イントレチャートニット柄",
    "intrecciato leather collar": "イントレチャートレザーの襟",
    "intrecciato leather elbow patches": "イントレチャートレザーのエルボーパッチ",
    "intrecciato leather patch on the back": "バックにイントレチャートレザーパッチ",
    "intrecciato motif": "イントレチャートモチーフ",
    "intrecciato nappa weave": "イントレチャートのナッパ織り",
    "intrecciato pattern": "イントレチャート柄",
    "intrecciato weave": "イントレチャート織り",
    "intrecciato weave pattern": "イントレチャート織り柄",
    "intrecciato workmanship": "イントレチャート技法",
    "intrecciato woven craftsmanship": "イントレチャート織り技法",
    "intrecciato woven detailing": "イントレチャート織りディテール",
    "intrecciato woven motif": "イントレチャート織りモチーフ",
    "intrecciato-finish lambskin interior": "イントレチャート仕上げのラムスキン内側",
    "invisible centre-back zip closure": "バック中央に見えないジップ留め",
    "invisible zip closure at the centre back": "バック中央に見えないジップ留め",
    "invisible zip fastening at the center back": "バック中央に見えないジップ留め",
    "jacquard loewe webbing tab on the back": "バックにジャカードのロエベウェビングタブ",
    "knot detail": "ノットディテール",
    "knot detail with vintage silver finish": "ヴィンテージシルバー仕上げのノットディテール",
    "knot metal detail on the front": "フロントにメタルノットディテール",
    "knotted drawstring closure": "結び目のドローストリング留め",
    "knotted handle": "結び目のハンドル",
    "knotted shoulder strap": "結び目のショルダーストラップ",
    "l monogram on the side": "サイドにLモノグラム",
    "l monogram on the side and embossed anagram motif on the tongue": "サイドにLモノグラム、タンにエンボスのアナグラムモチーフ",
    "l monogram on the side and embossed anagram on the tongue": "サイドにLモノグラム、タンにエンボスのアナグラム",
    "lace-trimmed neckline": "レーストリムのネックライン",
    "lamb leather lining": "ラムレザーライニング",
    "lambskin interior with intrecciato pattern": "イントレチャート柄のラムスキン内側",
    "lambskin leather lining": "ラムスキンレザーライニング",
    "lambskin lining": "ラムスキンライニング",
    "leather collar with intrecciato weave": "イントレチャート織りのレザー襟",
    "leather drawstring and hidden magnetic closure": "レザードローストリング、隠しマグネット留め",
    "leather elbow patches with intrecciato motif": "イントレチャートモチーフのレザーエルボーパッチ",
    "leather interior with intrecciato motif": "イントレチャートモチーフのレザー内側",
    "leather interior with intrecciato pattern": "イントレチャート柄のレザー内側",
    "leather knot detail": "レザーノットディテール",
    "leather lining": "レザーライニング",
    "leather loop at the back": "バックにレザーループ",
    "leather loop for shoulder carry": "肩掛け用レザーループ",
    "leather outsole": "レザーアウトソール",
    "leather outsole with injected rubber": "ラバー注入のレザーアウトソール",
    "leather patch with embossed intrecciato motif": "エンボスのイントレチャートモチーフ入りレザーパッチ",
    "leather patch with embossed intrecciato motif on the back": "バックにエンボスのイントレチャートモチーフ入りレザーパッチ",
    "leather shoulder insert with intrecciato pattern": "イントレチャート柄のレザーショルダーインサート",
    "leather sole with injected rubber": "ラバー注入のレザーソール",
    "leather sole with injected rubber insert": "ラバー注入インサート付きレザーソール",
    "leather sole with non-slip rubber insert": "滑り止めラバーインサート付きレザーソール",
    "leather sole with rubber insert": "ラバーインサート付きレザーソール",
    "leather sole with rubber island insert": "ラバーアイランドインサート付きレザーソール",
    "leather trims and handles with buckle and embossed loewe logo": "バックル&エンボスのロエベロゴ付きレザートリム&ハンドル",
    "leather upper with intrecciato motif": "イントレチャートモチーフのレザーアッパー",
    "leather upper with woven motif": "織りモチーフのレザーアッパー",
    "leather-trimmed internal mirror": "レザートリムの内側ミラー",
    "lettering logo on the insole": "インソールにレタリングロゴ",
    "lettering logo on the sides": "サイドにレタリングロゴ",
    "lightweight": "軽量",
    "lightweight calfskin interior": "軽量カーフスキンの内側",
    "lightweight calfskin lining": "軽量カーフスキンライニング",
    "lightweight design for comfortable wear": "快適な着用感の軽量デザイン",
    "lightweight geometric structure designed to fold completely": "完全に折りたためる軽量なジオメトリック構造",
    "lightweight geometric structure designed to fold completely flat": "完全にフラットに折りたためる軽量なジオメトリック構造",
    "lightweight grain de poudre wool fabric": "軽量なグラン・ド・プードルウール素材",
    "lightweight rubber outsole extending to the toe": "トゥまで延びる軽量ラバーアウトソール",
    "lightweight rubber sole extending to the toe": "トゥまで延びる軽量ラバーソール",
    "lined bodice and short skirt lining": "ライニング付きボディス、ショートスカートライニング",
    "lined garment": "ライニング仕様",
    "lined interior with one zip pocket and one slip pocket": "ライニング内側にジップポケット1つとスリップポケット1つ",
    "lined side pockets with snap-button closure": "スナップボタン留めのライニング付きサイドポケット",
    "lining in lambskin leather": "ラムスキンレザーのライニング",
    "loewe injected rubber detail on the back tongue": "バックタンにラバー注入のロエベディテール",
    "loewe injected tpu outsole": "TPU注入のロエベアウトソール",
    "loewe jacquard webbing on the back": "バックにジャカードのロエベウェビング",
    "loewe logo embossed in gold or silver": "ゴールドまたはシルバーのエンボスロエベロゴ",
    "loewe logo printed on the insole": "インソールにロエベロゴプリント",
    "logo details and logo on the back": "ロゴディテール、バックにロゴ",
    "logo label on the tongue": "タンにロゴラベル",
    "logo lettering on the front": "フロントにロゴレタリング",
    "logo patch on the tongue": "タンにロゴパッチ",
    "long puff sleeves with elastic cuffs": "ゴム仕立ての袖口のロングパフスリーブ",
    "long puff sleeves with elasticated cuffs": "ゴム仕立ての袖口のロングパフスリーブ",
    "long sleeves with fitted cuffs": "フィットする袖口の長袖",
    "loop for shoulder carry": "肩掛け用ループ",
    "lwg gold-certified tannery": "LWGゴールド認証タンナー",
    "magnetic button closure": "マグネットボタン留め",
    "magnetic flap closure": "マグネットフラップ留め",
    "magnetic tab closure": "マグネットタブ留め",
    "medium-weight non-stretch fabric with a defined structure": "しっかりとした構造のミディアムウェイトノンストレッチファブリック",
    "mesh and shearling upper with an asymmetrical rounded toe": "メッシュ&シアリング素材アッパー、アシンメトリーなラウンドトゥ",
    "mesh and shearling upper with asymmetrical rounded toe": "メッシュ&シアリング素材アッパー、アシンメトリーなラウンドトゥ",
    "metal buckle": "メタルバックル",
    "metal cross-body chain strap": "メタルのクロスボディチェーンストラップ",
    "metal detail with engraved anagram": "アナグラム刻印入りメタルディテール",
    "metal hardware with vibrato brass finish": "ヴィブラート真鍮仕上げのメタル金具",
    "metal rim detail at the bottom": "底にメタルリムディテール",
    "metal temples with iconic teardrop-shaped tips": "アイコニックな涙型チップのメタルテンプル",
    "metallic pebble detail with engraved anagram medallion": "アナグラムメダリオン刻印入りのメタリックペブルディテール",
    "mid kitten heel": "ミッドキトンヒール",
    "mid-length puff sleeves with elasticated cuffs": "ゴム仕立ての袖口のミディ丈パフスリーブ",
    "mid-rise elasticated waist": "ゴム仕立てのミッドライズウエスト",
    "mid-rise waist and straight leg": "ミッドライズウエスト、ストレートレッグ",
    "mid-rise with matching adjustable belt": "お揃いのアジャスタブルベルト付きミッドライズ",
    "mid-rise, straight leg": "ミッドライズ、ストレートレッグ",
    "minimalist aesthetic with contemporary elegance": "コンテンポラリーなエレガンスのミニマルな美学",
    "natural wax finish": "ナチュラルなワックス仕上げ",
    "nylon lining": "ナイロンライニング",
    "one central compartment": "中央にコンパートメント1つ",
    "one compartment with internal zip pocket": "内側にジップポケット付きコンパートメント1つ",
    "one flap pocket on the back": "バックにフラップポケット1つ",
    "one front pocket with magnetic closure": "マグネット留めのフロントポケット1つ",
    "one interior zip pocket with intrecciato detail": "イントレチャートディテール入り内側ジップポケット1つ",
    "one internal flat pocket": "内側にフラットポケット1つ",
    "one internal slip pocket": "内側にスリップポケット1つ",
    "one internal zip pocket and two open flat pockets": "内側にジップポケット1つ、オープンフラットポケット2つ",
    "one main compartment with magnetic closure": "マグネット留めのメインコンパートメント1つ",
    "one main compartment with one internal zip pocket": "メインコンパートメント1つ、内側にジップポケット1つ",
    "one patch pocket on the chest": "胸元にパッチポケット1つ",
    "one zip coin pocket": "ジップ式コインポケット1つ",
    "one zipped coin pocket": "ジップ式コインポケット1つ",
    "oval metal frame": "オーバルメタルフレーム",
    "oversized metal anagram motif": "オーバーサイズのメタルアナグラムモチーフ",
    "pack of 3 pairs of socks in different colors included": "異なるカラーのソックス3足セット付き",
    "padded insole": "パディング入りインソール",
    "padded insole and injected tpu outsole with loewe branding": "パディング入りインソール、ロエベブランディングのTPU注入アウトソール",
    "padded leather insole": "パディング入りレザーインソール",
    "padded leather insole and leather lining": "パディング入りレザーインソール、レザーライニング",
    "padded leather insole with printed loewe logo": "ロエベロゴプリント入りパディングレザーインソール",
    "padded shoulders": "パディング入りショルダー",
    "palladium-finish metallic details": "パラジウム仕上げのメタリックディテール",
    "palladium-tone hardware": "パラジウムトーンの金具",
    "panel construction": "パネル仕立て",
    "partial side slits": "部分的なサイドスリット",
    "partially lined": "部分的にライニング仕様",
    "pattern print": "柄プリント",
    "pebble-shaped metal detail with engraved anagram on the lower lace": "下部レースにアナグラム刻印入りペブル型メタルディテール",
    "personalisation bar": "パーソナライズバー",
    "petal toe": "花びら型トゥ",
    "petal-shaped toe": "花びら型トゥ",
    "piccolo intrecciato weave": "イントレチャート・ピッコロ織り",
    "pointed toe": "ポインテッドトゥ",
    "polished finish": "ポリッシュ仕上げ",
    "polyamide lenses with 39% bio-based content": "39%バイオベース素材のポリアミドレンズ",
    "polyamide lenses with 39% bio-based material": "39%バイオベース素材のポリアミドレンズ",
    "polyamide lenses with bio-based content": "バイオベース素材のポリアミドレンズ",
    "preformed rubber sole with embossed anagram motif": "エンボスのアナグラムモチーフ入り成形ラバーソール",
    "pressed crease front and back": "フロント&バックにプレスクリース",
    "printed lettering logo on the insole": "インソールにレタリングロゴプリント",
    "printed pattern": "プリント柄",
    "puff sleeves with elasticated cuffs": "ゴム仕立ての袖口のパフスリーブ",
    "raised hem with turn-up": "折り返しの高めの裾",
    "rear clip fastening": "バックにクリップ留め",
    "rear pull tab with embossed anagram logo": "エンボスのアナグラムロゴ入りバックプルタブ",
    "rear v detail": "バックにVディテール",
    "rear vent": "バックベント",
    "refined stitching": "洗練されたステッチ",
    "regular bomber silhouette with a straight body line": "ストレートなボディラインのレギュラーなボンバーシルエット",
    "regular elongated silhouette through the shoulders and torso": "肩&胴部が縦長のレギュラーシルエット",
    "regular fit with standard length": "標準丈のレギュラーフィット",
    "regular fit, regular length": "レギュラーフィット、レギュラー丈",
    "relaxed through the hips and legs": "ヒップ&レッグにゆとりのあるシルエット",
    "removable and adjustable shoulder strap": "取り外し&調整可能なショルダーストラップ",
    "removable chain belt": "取り外し可能なチェーンベルト",
    "removable cups": "取り外し可能なカップ",
    "removable internal zip pouch": "取り外し可能な内側ジップポーチ",
    "removable leather address tag with cord and key ring": "コード&キーリング付き取り外し可能なレザーアドレスタグ",
    "removable leather collar with intrecciato weave": "イントレチャート織りの取り外し可能なレザー襟",
    "removable leather neck strap with intrecciato motif": "イントレチャートモチーフの取り外し可能なレザーネックストラップ",
    "removable macrame belt": "取り外し可能なマクラメベルト",
    "removable matching belt": "お揃いの取り外し可能なベルト",
    "removable rope belt with beads": "ビーズ付き取り外し可能なロープベルト",
    "removable suede leather pouch with zip closure": "ジップ留めの取り外し可能なスエードレザーポーチ",
    "removable thin belt with beaded ends to tie at the waist": "ビーズ端の取り外し可能な細ベルト(ウエストで結ぶ)",
    "removable tubular leather shoulder strap": "取り外し可能なチューブ状レザーショルダーストラップ",
    "removable waist belt": "取り外し可能なウエストベルト",
    "reversible design with ecru suede interior": "エクリュのスエード内側、リバーシブルデザイン",
    "ribbon detail on the temples with a gold finish": "ゴールド仕上げのテンプルにリボンディテール",
    "ring and circular tag with engraved logo": "ロゴ刻印入りリング&丸型タグ",
    "rounded neckline": "ラウンドネックライン",
    "rounded neckline with gold-tone chain and v cut-out": "ゴールドトーンのチェーンとVカットアウト付きラウンドネックライン",
    "rounded shape": "ラウンドシェイプ",
    "rubber outsole with embossed anagram pattern": "エンボスのアナグラム柄入りラバーアウトソール",
    "rubber sole with embossed anagram motif": "エンボスのアナグラムモチーフ入りラバーソール",
    "rubber sole with low heel": "低めのヒールのラバーソール",
    "ruched back bodice with concealed zip fastening": "隠しジップ留めのシャーリングバックボディス",
    "ruffle-trimmed bodice": "フリルトリムのボディス",
    "ruffled bodice": "フリル付きボディス",
    "scalloped lace trims": "スカラップのレーストリム",
    "scarf detail on the front": "フロントにスカーフディテール",
    "sculpted shoulder construction inspired by the cabat bag": "カバットバッグにインスパイアされた造形的なショルダー仕立て",
    "sculptural hoop silhouette with clean, geometric lines": "すっきりとしたジオメトリックラインの彫刻的なフープシルエット",
    "sculptural knot lock metal closure": "彫刻的なノットロックメタル留め",
    "sculptural temples with iconic sardine shape": "アイコニックなサーディンシェイプの彫刻的なテンプル",
    "secure closure": "しっかりとした留め具",
    "shapeable memory flap": "形状記憶フラップ",
    "shell-shaped charms at the neckline": "ネックラインにシェル型チャーム",
    "short handle and removable, adjustable shoulder strap": "ショートハンドル、取り外し&調整可能なショルダーストラップ",
    "short puff sleeves": "半袖のパフスリーブ",
    "side slip pockets": "サイドにスリップポケット",
    "side support": "サイドサポート",
    "signature knot buckle in gold-finish metal": "ゴールド仕上げメタルのシグネチャーノットバックル",
    "signature knot detail": "シグネチャーのノットディテール",
    "signature petal-shaped toe": "シグネチャーの花びら型トゥ",
    "silver loewe pebble anagram detail": "シルバーのロエベペブルアナグラムディテール",
    "silver-finish metal hardware": "シルバー仕上げのメタル金具",
    "silver-tone buttons with anagram logo on the front": "フロントにアナグラムロゴ入りシルバートーンボタン",
    "silver-tone metal hardware": "シルバートーンのメタル金具",
    "single compartment": "コンパートメント1つ",
    "single compartment with zipped pocket": "ジップポケット付きコンパートメント1つ",
    "single handle": "ハンドル1つ",
    "single vent": "シングルベント",
    "single-breasted two-button closure": "ボタン2つのシングルブレスト留め",
    "six card slots": "カードスロット6つ",
    "six interior card slots": "内側にカードスロット6つ",
    "slanted front pockets, back patch pockets, side pocket, and hammer loop": "斜めのフロントポケット、バックにパッチポケット、サイドポケット、ハンマーループ",
    "slanted heel": "斜めヒール",
    "sliding cross-body strap": "スライド式クロスボディストラップ",
    "sliding crossbody chain with leather shoulder pad": "レザーショルダーパッド付きスライド式クロスボディチェーン",
    "sliding knot details": "スライド式ノットディテール",
    "sliding shoulder strap": "スライド式ショルダーストラップ",
    "slightly fitted at the waist with a relaxed skirt": "ウエストにややフィット、ゆとりのあるスカート",
    "slightly raised topline that lifts the instep": "甲を持ち上げるやや高めのトップライン",
    "sock-like inner construction": "ソックスのような内側仕立て",
    "sock-like internal construction": "ソックスのような内側仕立て",
    "soft leather with intrecciato weave": "イントレチャート織りのソフトレザー",
    "soft nappa leather construction": "ソフトナッパレザー仕立て",
    "soft nappa leather construction with intrecciato detail": "イントレチャートディテールのソフトナッパレザー仕立て",
    "soft suede with intrecciato weaving": "イントレチャート織りのソフトスエード",
    "sole with leather insert": "レザーインサート付きソール",
    "solid block heel": "無地のブロックヒール",
    "spiral embellishments with gold-tone finish": "ゴールドトーン仕上げのスパイラル装飾",
    "square neckline": "スクエアネックライン",
    "standard fit with slightly loose cut": "やや緩めのスタンダードフィット",
    "straight drape": "ストレートなドレープ",
    "straight leg": "ストレートレッグ",
    "suede inserts": "スエードインサート",
    "suede interior": "スエード内側",
    "suede lining": "スエードライニング",
    "supplied with two pairs of laces": "レース2組付き",
    "supplied with two pairs of tubular laces": "チューブ状レース2組付き",
    "textile lining": "テキスタイルライニング",
    "thin straps": "細いストラップ",
    "three card slots and one central pocket": "カードスロット3つと中央ポケット1つ",
    "three carrying options: short handle and removable strap for shoulder or crossbody wear": "3通りの持ち方：ショートハンドル&肩掛け・クロスボディ対応の取り外し可能なストラップ",
    "tonal lambskin leather lining": "トーンオントーンのラムスキンレザーライニング",
    "tonal leather shoulder strap": "トーンオントーンのレザーショルダーストラップ",
    "tonal molded tpu inserts": "トーンオントーンの成形TPUインサート",
    "tone-on-tone jacquard logo shoulder strap": "トーンオントーンのジャカードロゴショルダーストラップ",
    "tone-on-tone laces with metal tips": "メタルチップ付きトーンオントーンのレース",
    "tone-on-tone lambskin lining": "トーンオントーンのラムスキンライニング",
    "tone-on-tone molded tpu inserts": "トーンオントーンの成形TPUインサート",
    "top handle": "トップハンドル",
    "top handle with detail featuring a logo carabiner": "ロゴカラビナディテール付きトップハンドル",
    "top only (bottom sold separately)": "トップのみ(ボトムは別売り)",
    "top zip fastening": "トップジップ留め",
    "transparent embossed rubber outsole": "透明でエンボス加工のラバーアウトソール",
    "transparent rubber sole": "透明ラバーソール",
    "triangle logo detail on the back": "バックにトライアングルロゴディテール",
    "triangle logo on the back": "バックにトライアングルロゴ",
    "trunk-shaped brass buckle": "トランク型真鍮バックル",
    "two flap chest pockets with button closure": "ボタン留めの胸フラップポケット2つ",
    "two internal open pockets and one internal zip pocket": "内側にオープンポケット2つ、ジップポケット1つ",
    "two leather handles": "レザーハンドル2つ",
    "two main compartments": "メインコンパートメント2つ",
    "two sets of laces included": "レース2組付き",
    "two top handles": "トップハンドル2つ",
    "two-tone effect": "ツートーン効果",
    "two-tone striped pattern with tightly woven sections alternating with openwork areas": "密に織られたセクションと透かし編みが交互になるツートーンストライプ柄",
    "unlined": "ライニングなし",
    "unlined design": "ライニングなしデザイン",
    "unpigmented leather with natural grain and shading, making each piece unique": "顔料無添加レザー、自然なグレインと陰影で1点ごとに異なる表情",
    "versatile design to wear on the shoulder, crossbody or handheld": "肩掛け・クロスボディ・手持ちに対応する万能デザイン",
    "versatile shape": "万能なシェイプ",
    "vn preserve calfskin made with the biobasedleather® process": "バイオベースドレザー製法によるVNプリザーブカーフスキン",
    "voluminous gathering": "ボリューム感のあるギャザー",
    "water-repellent finish": "撥水加工",
    "waxed cotton lace-up closure": "ワックス加工コットンのレースアップ留め",
    "wear crossbody or on the shoulder": "クロスボディまたは肩掛けで着用可能",
    "wide hem": "幅広の裾",
    "wide short sleeves with dropped shoulders": "ドロップショルダーの幅広の半袖",
    "wide, rounded leg design": "幅広でラウンドしたレッグデザイン",
    "wide-leg silhouette": "ワイドレッグシルエット",
    "woven cassette pattern on one side and smooth leather on the other": "片面はカセット織り柄、もう片面はスムースレザー",
    "woven leather upper": "織り仕立てのレザーアッパー",
    "wraparound construction": "ラップアラウンド仕立て",
    "zip and clasp closure": "ジップ&クラスプ留め",
    "zip closure with calf-leather puller": "カーフレザーのプラー付きジップ留め",
    "zip closure with calfskin leather pull": "カーフスキンレザーのプル付きジップ留め",
    "zip closure with two leather pulls": "レザープル2つ付きジップ留め",
})

# Fourth batch: a 300-item round3 selection pulled in Saint Laurent's
# Cassandre motif vocabulary heavily, plus more Loewe/Moncler/Jil
# Sander terms and sneaker-technical vocabulary (EVA midsole, Vibram
# outsole, Gore-Tex) the earlier three batches never saw.
_ENGLISH_BULLET_TRANSLATIONS.update({
    "100% uva/uvb protection": "UVA/UVBを100%カット",
    "3d embroidered logo": "3D刺繍ロゴ",
    "a-line silhouette with front draping": "フロントドレープのAラインシルエット",
    "additional external d-ring to customize the style": "スタイルをカスタマイズできる外側のDリング",
    "additional external d-ring to personalize the style": "スタイルをパーソナライズできる外側のDリング",
    "adjustable ankle strap with saint laurent paris engraving": "サンローランパリの刻印入りアジャスタブルアンクルストラップ",
    "adjustable belt": "アジャスタブルベルト",
    "adjustable belt with pin buckle": "ピンバックル付きアジャスタブルベルト",
    "adjustable design": "アジャスタブルデザイン",
    "adjustable double-layer hem": "アジャスタブルなダブルレイヤーの裾",
    "adjustable drawstring at the back": "バックにアジャスタブルなドローストリング",
    "adjustable fit with logo buckle": "ロゴバックルでフィット感を調整可能",
    "adjustable fit with square buckle with engraved logo": "刻印ロゴ入りスクエアバックルでフィット感を調整可能",
    "adjustable front belt and adjustable side “d” tabs": "アジャスタブルなフロントベルト、サイドにアジャスタブルなDタブ",
    "adjustable shoulder strap for versatile carry": "多様な持ち方ができるアジャスタブルショルダーストラップ",
    "adjustable shoulder strap for versatile styling": "スタイリングの幅が広がるアジャスタブルショルダーストラップ",
    "adjustable shoulder straps": "アジャスタブルショルダーストラップ",
    "adjustable side belt with circular buckle detail": "円形バックルディテール付きアジャスタブルサイドベルト",
    "adjustable size with square buckle featuring engraved logo": "刻印ロゴ入りスクエアバックルでサイズ調整可能",
    "adjustable sliding-knot closure": "スライド式ノット留めで調整可能",
    "adjustable top handle": "アジャスタブルトップハンドル",
    "almond peep-toe design": "アーモンド型ピークトゥデザイン",
    "almond toe": "アーモンドトゥ",
    "anagram buckle": "アナグラムバックル",
    "anagram embroidery on the front": "フロントにアナグラム刺繍",
    "anagram logo embossed on the flap": "フラップにエンボスのアナグラムロゴ",
    "anagram logo embroidered on the chest": "胸元にアナグラムロゴ刺繍",
    "anagram metal buckle with palladium finish": "パラジウム仕上げのアナグラムメタルバックル",
    "anchor buckle": "アンカーバックル",
    "applied anagram embroidery on the back": "バックにアナグラム刺繍",
    "asymmetric silhouette": "アシンメトリーなシルエット",
    "asymmetrical hem": "アシンメトリーな裾",
    "automatic magnetic closure": "オートマチックなマグネット留め",
    "back exterior pocket": "バック外側にポケット",
    "back slit": "バックスリット",
    "back yoke with storm flap": "ストームフラップ付きバックヨーク",
    "baguette-shaped metal feet": "バゲット型のメタル脚部金具",
    "banknote slot": "紙幣入れ",
    "batwing sleeves": "バットウィングスリーブ",
    "belt loops at the waist": "ウエストにベルトループ",
    "beveled platform": "面取りされたプラットフォーム",
    "bill compartment": "紙幣入れ",
    "black chevron quilted stitching": "ブラックのシェブロンキルティングステッチ",
    "boat neckline with button detail": "ボタンディテール付きボートネックライン",
    "bowling-style design": "ボウリングスタイルデザイン",
    "boxy": "ボクシー",
    "boxy fit": "ボクシーフィット",
    "brass cassandre logo decoration": "真鍮のCassandreロゴ装飾",
    "breathable and washable ortholite insole": "通気性&洗濯可能なOrtholiteインソール",
    "breathable cushioned ortholite insole": "通気性のあるクッション性Ortholiteインソール",
    "breathable, cushioned and washable ortholite footbed": "通気性&クッション性&洗濯可能なOrtholiteフットベッド",
    "bronze-colored metal hardware": "ブロンズカラーのメタル金具",
    "bronze-coloured hardware": "ブロンズカラーの金具",
    "bronze-coloured metal hardware": "ブロンズカラーのメタル金具",
    "bronze-tone brass hardware": "ブロンズトーンの真鍮金具",
    "bronze-tone hardware": "ブロンズトーンの金具",
    "bronze-tone metal details": "ブロンズトーンのメタルディテール",
    "bronze-tone metal hardware": "ブロンズトーンのメタル金具",
    "bronze-tone metal parts": "ブロンズトーンのメタルパーツ",
    "bronze-tone metal ysl initials": "ブロンズトーンのメタルYSLイニシャル",
    "bronze-toned metal hardware": "ブロンズトーンのメタル金具",
    "butterfly clasp closure": "バタフライクラスプ留め",
    "buttoned hem": "ボタン付きの裾",
    "calf leather lining": "カーフレザーライニング",
    "calfskin leather lining": "カーフスキンレザーライニング",
    "calfskin leather pullers": "カーフスキンレザーのプラー",
    "can be carried by hand or shoulder": "手持ち・肩掛けどちらも可能",
    "can be worn on the shoulder": "肩掛け可能",
    "can be worn on the shoulder or crossbody": "肩掛け・クロスボディどちらも可能",
    "can be worn on the shoulder, crossbody or handheld": "肩掛け・クロスボディ・手持ちに対応",
    "carbon fiber layer between midsole and outsole": "ミッドソールとアウトソールの間にカーボンファイバー層",
    "carbon fibre layer between the midsole and outsole": "ミッドソールとアウトソールの間にカーボンファイバー層",
    "cassandre decoration and carre rive gauche quilting": "Cassandre装飾とCarre Rive Gaucheキルティング",
    "cassandre decoration and carre rive gauche topstitching": "Cassandre装飾とCarre Rive Gaucheトップステッチ",
    "cassandre decoration with chevron quilting": "シェブロンキルティングのCassandre装飾",
    "cassandre detail on the front": "フロントにCassandreディテール",
    "cassandre logo detail": "Cassandreロゴディテール",
    "cassandre logo on the front": "フロントにCassandreロゴ",
    "cassandre logo plaque": "Cassandreロゴプレート",
    "cassandre metal decoration with bronze finish": "ブロンズ仕上げのCassandreメタル装飾",
    "cassandre metal logo on the front": "フロントにCassandreメタルロゴ",
    "cassandre motif at the center": "中央にCassandreモチーフ",
    "cassandre plaque on the front": "フロントにCassandreプレート",
    "center back seam": "バック中央にシーム",
    "certified cotton lining": "認証コットンのライニング",
    "certified silk": "認証シルク",
    "chain and leather shoulder strap": "チェーン&レザーのショルダーストラップ",
    "chain shoulder strap": "チェーンショルダーストラップ",
    "chain shoulder strap with drawstring": "ドローストリング付きチェーンショルダーストラップ",
    "chain shoulder strap with leather shoulder pad": "レザーショルダーパッド付きチェーンショルダーストラップ",
    "chain strap with leather insert": "レザーインサート付きチェーンストラップ",
    "charm with cassandre logo": "Cassandreロゴ入りチャーム",
    "checked pattern": "チェック柄",
    "chest patch pocket with cassandre embroidery": "Cassandre刺繍入り胸パッチポケット",
    "chest patch pockets and seam pockets": "胸パッチポケットとシームポケット",
    "chevron and diamond quilted stitching": "シェブロン&ダイヤモンドキルティングステッチ",
    "chevron quilted stitching": "シェブロンキルティングステッチ",
    "chevron quilted topstitching": "シェブロンキルティングトップステッチ",
    "chrome-free and metal-free tanned leather": "クロムフリー&メタルフリーなめしレザー",
    "classic embossed suede collar with contrasting corduroy-effect finish": "コントラストのコーデュロイ風仕上げのクラシックなエンボススエードカラー",
    "classic yoke": "クラシックなヨーク",
    "clip closure": "クリップ留め",
    "coin pocket with snap-button closure": "スナップボタン留めのコインポケット",
    "compact and lightweight fabric": "コンパクト&軽量なファブリック",
    "concealed front button closure": "隠しフロントボタン留め",
    "concealed front button placket": "隠しフロントボタン前立て",
    "concealed front closure with hook and zip": "フック&ジップの隠しフロント留め",
    "construction with stitching and folded panels": "ステッチ&折りパネルの仕立て",
    "contrast collar": "コントラストの襟",
    "contrast embossed lettering logo on the front": "フロントにコントラストのエンボスレタリングロゴ",
    "contrast leather details": "コントラストのレザーディテール",
    "contrasting all-over loewe embroidery": "オールオーバーにコントラストのロエベ刺繍",
    "contrasting embossed lettering logo on the front": "フロントにコントラストのエンボスレタリングロゴ",
    "contrasting embossed logo": "コントラストのエンボスロゴ",
    "contrasting embossed logo motif": "コントラストのエンボスロゴモチーフ",
    "contrasting stripe details": "コントラストのストライプディテール",
    "contrasting striped double-layer collar and cuffs": "コントラストのストライプダブルレイヤーの襟と袖口",
    "cotton lining": "コットンライニング",
    "covered stiletto heel": "カバードスティレットヒール",
    "crinkled effect": "クリンクル加工",
    "crossbody or carried by hand": "クロスボディまたは手持ち",
    "crossed bodice with ruching": "クロスしたシャーリングボディス",
    "crossover neckline": "クロスオーバーネックライン",
    "cuffs and waist closure": "袖口&ウエスト留め",
    "curb chain": "カーブチェーン",
    "decorated with cassandre": "Cassandreで装飾",
    "detachable and adjustable strap": "取り外し&調整可能なストラップ",
    "detachable loewe tag embossed in gold or silver with a hidden pocket and balloon-shaped dice": "ゴールドまたはシルバーのエンボスロエベタグ(取り外し可能)、隠しポケット、バルーン型のサイコロ付き",
    "detachable zip-fastened pouch": "取り外し可能なジップ留めポーチ",
    "diamond stitch pattern": "ダイヤモンドステッチ柄",
    "discreet magnetic closure": "目立たないマグネット留め",
    "double back vent": "ダブルバックベント",
    "double l embroidery below the chest": "胸元下にダブルL刺繍",
    "double l embroidery on the chest": "胸元にダブルL刺繍",
    "double l embroidery on the chest pocket": "胸ポケットにダブルL刺繍",
    "double l embroidery on the front": "フロントにダブルL刺繍",
    "double l embroidery positioned below the bust": "バスト下にダブルL刺繍",
    "double leather handles": "レザーハンドル2つ",
    "double thick strap": "厚手のダブルストラップ",
    "double-breasted design with six gold-tone buttons": "ゴールドトーンボタン6つのダブルブレストデザイン",
    "double-breasted front button closure": "ダブルブレストのフロントボタン留め",
    "double-layer striped contrast collar and cuffs": "ダブルレイヤーのストライプ、コントラストの襟と袖口",
    "drawstring and snap-button closure": "ドローストリング&スナップボタン留め",
    "drawstring hem": "ドローストリングの裾",
    "drawstring sides to adjust the silhouette": "シルエットを調整できるサイドのドローストリング",
    "dust bag included": "保存袋付き",
    "eight credit card slots": "カードスロット8つ",
    "elastic side panels": "伸縮性のあるサイドパネル",
    "elasticated neckline and cuffs": "ゴム仕立てのネックラインと袖口",
    "elasticated waistband with adjustable drawstring": "調整可能なドローストリング付きゴム仕立てウエストバンド",
    "elongated silhouette": "縦長のシルエット",
    "embossed anagram and engraved internal plaque": "エンボスのアナグラムと内側の刻印プレート",
    "embossed anagram logo": "エンボスのアナグラムロゴ",
    "embossed anagram motif": "エンボスのアナグラムモチーフ",
    "embossed anagram motif and loewe engraved plaque inside": "エンボスのアナグラムモチーフ、内側にロエベの刻印プレート",
    "embossed anagram motif on the back": "バックにエンボスのアナグラムモチーフ",
    "embossed contrast logo": "コントラストのエンボスロゴ",
    "embossed double l and loewe logo": "エンボスのダブルL&ロエベロゴ",
    "embossed double l logo on the chest pocket": "胸ポケットにエンボスのダブルLロゴ",
    "embossed double l suede leather detail on the back": "バックにエンボスのダブルLスエードレザーディテール",
    "embossed lettering logo on the front": "フロントにエンボスのレタリングロゴ",
    "embossed loewe lettering on the chest pocket": "胸ポケットにエンボスのロエベレタリング",
    "embossed loewe logo inside": "内側にエンボスのロエベロゴ",
    "embossed loewe logo with gold- or silver-tone finish": "ゴールドまたはシルバートーン仕上げのエンボスロエベロゴ",
    "embossed logo signature on the front": "フロントにエンボスのロゴシグネチャー",
    "embossed silver logo lettering": "シルバーのエンボスロゴレタリング",
    "embossed tone-on-tone anagram logo": "トーンオントーンのエンボスアナグラムロゴ",
    "embroidered anagram logo on the chest": "胸元にアナグラムロゴ刺繍",
    "embroidered anagram on the front": "フロントにアナグラム刺繍",
    "embroidered cassandre logo on the front": "フロントにCassandreロゴ刺繍",
    "embroidered double l logo on the chest": "胸元にダブルLロゴ刺繍",
    "embroidered logo on the front": "フロントにロゴ刺繍",
    "engraved saint laurent logo": "サンローランロゴの刻印",
    "eva midsole": "EVAミッドソール",
    "eva midsole for enhanced flexibility": "柔軟性を高めるEVAミッドソール",
    "eva midsole for flexibility and cushioning": "柔軟性&クッション性のEVAミッドソール",
    "eva midsole for lightness and flexibility": "軽さ&柔軟性のEVAミッドソール",
    "eva midsole for lightweight cushioning": "軽量なクッション性のEVAミッドソール",
    "eva tread": "EVAトレッド",
    "external d-ring for personalized charm": "パーソナライズチャーム用の外側Dリング",
    "external zip pocket": "外側にジップポケット",
    "fabric footbed": "ファブリックフットベッド",
    "fabric insole": "ファブリックインソール",
    "fabric lining": "ファブリックライニング",
    "finely grained leather with tone-on-tone suede lining": "トーンオントーンのスエードライニング付き細かいグレインレザー",
    "fits small, regular length": "やや小さめ、レギュラー丈",
    "five adjustment holes": "調整穴5つ",
    "flap closure": "フラップ留め",
    "flap top with automatic magnetic closure": "オートマチックなマグネット留めのフラップトップ",
    "flap with cassandre logo": "Cassandreロゴ入りフラップ",
    "flounced hem with cassandre charm": "Cassandreチャーム付きフレアヘム",
    "foldable design or zip closure option": "折りたたみ可能なデザイン、またはジップ留めオプション",
    "four receipt compartments": "レシート入れ4つ",
    "four-button cuffs": "袖口にボタン4つ",
    "four-button cuffs, padded shoulders and back vent": "袖口にボタン4つ、パディング入りショルダー、バックベント",
    "four-stitch logo label at the back": "バックにFour Stitchesロゴラベル",
    "four-stitch logo label on the front": "フロントにFour Stitchesロゴラベル",
    "frame compatible with prescription lenses": "度付きレンズ対応フレーム",
    "french collar": "フレンチカラー",
    "front button closure and buttoned cuffs": "フロントボタン留め、ボタン付き袖口",
    "front button closure; buttoned cuffs": "フロントボタン留め、ボタン付き袖口",
    "front button placket": "フロントボタン前立て",
    "front cassandre hook closure": "フロントにCassandreフック留め",
    "front closure with concealed button, hook and zip": "隠しボタン&フック&ジップのフロント留め",
    "front closure with snap button and zip fly": "スナップボタン&ジップフライのフロント留め",
    "front draping detail": "フロントにドレープディテール",
    "front flap pockets": "フロントにフラップポケット",
    "front flap with magnetic closure": "マグネット留めのフロントフラップ",
    "front flap with magnetic closure and metal logo": "マグネット留め&メタルロゴのフロントフラップ",
    "front flap with magnetic closure and metallic logo": "マグネット留め&メタリックロゴのフロントフラップ",
    "front half zip": "フロントハーフジップ",
    "front metal logo": "フロントにメタルロゴ",
    "front pockets": "フロントポケット",
    "front two-button closure": "フロントボタン2つ留め",
    "gathered design with side knots": "サイドにノットのあるギャザーデザイン",
    "geometric cube-shaped design": "ジオメトリックなキューブ型デザイン",
    "geometric motif design": "ジオメトリックモチーフデザイン",
    "geometric pattern design": "ジオメトリック柄デザイン",
    "geometric puzzle motif": "ジオメトリックなPuzzleモチーフ",
    "geometric puzzle pattern": "ジオメトリックなPuzzle柄",
    "glass pearls in different sizes": "サイズ違いのガラスパール",
    "gold cassandre logo on the front": "フロントにゴールドのCassandreロゴ",
    "gold lettering logo on the side": "サイドにゴールドのレタリングロゴ",
    "gold-tone brass hardware": "ゴールドトーンの真鍮金具",
    "gold-tone metal anagram": "ゴールドトーンのメタルアナグラム",
    "gold-tone metal anagram buckle": "ゴールドトーンのメタルアナグラムバックル",
    "gold-tone metal cassandre logo on the side": "サイドにゴールドトーンのメタルCassandreロゴ",
    "gold-tone metal details": "ゴールドトーンのメタルディテール",
    "gold-tone metal parts": "ゴールドトーンのメタルパーツ",
    "grosgrain lining": "グログランライニング",
    "hammered finish": "ハンマード仕上げ",
    "hand-stitched moc toe": "手縫いのモックトゥ",
    "handcrafted crochet with oversized proportions": "オーバーサイズのハンドメイドクロシェ",
    "handles with fastening elements": "留め具付きハンドル",
    "hanging tassel detail": "垂れ下がるタッセルディテール",
    "herringbone cotton canvas lining": "ヘリンボーンコットンキャンバスのライニング",
    "hidden front button closure": "隠しフロントボタン留め",
    "hidden front closure with button and zip": "ボタン&ジップの隠しフロント留め",
    "hidden hook-and-eye closure": "隠しホック留め",
    "hidden side pockets": "隠しサイドポケット",
    "high-rise waist with belt loops and adjustable belt with double-prong buckle": "ベルトループ付きハイライズウエスト、ダブルピンバックルのアジャスタブルベルト",
    "high-traction vibram megagrip rubber outsole": "高いグリップ力のVibram Megagripラバーアウトソール",
    "hood": "フード",
    "hood with flamenco-inspired leather drawstring": "フラメンコにインスパイアされたレザードローストリング付きフード",
    "hook fastening": "フック留め",
    "iconic cassandre ysl logo in metal on the front": "フロントにアイコニックなメタルCassandre YSLロゴ",
    "iconic four-stitch logo label at the back": "バックにアイコニックなFour Stitchesロゴラベル",
    "iconic geometric lines and cuboid silhouette": "アイコニックなジオメトリックライン、キューボイドシルエット",
    "iconic loop with ysl inscription": "YSLの刻印入りアイコニックなループ",
    "iconic monogram metal detail on the vamp": "ヴァンプにアイコニックなモノグラムメタルディテール",
    "integrated multicolored leather layers for added depth and volume": "奥行きとボリュームを加えるマルチカラーレザーのレイヤー",
    "interior flat leather pocket": "内側にフラットレザーポケット",
    "interior with two compartments": "内側にコンパートメント2つ",
    "interior zip pocket": "内側にジップポケット",
    "interlaced straps": "編み込みストラップ",
    "internal welt pockets": "内側にウェルトポケット",
    "intertwined metal ysl logo on the front": "フロントに絡み合うメタルYSLロゴ",
    "jil sander logo printed on the back": "バックにジル・サンダーロゴプリント",
    "knee-high silhouette with minimalist style": "ミニマルなニーハイシルエット",
    "knit sock construction for easier wear": "着脱しやすいニットソックス仕立て",
    "knit sock for easy entry": "履きやすいニットソックス",
    "knotted-edge design": "結び目のエッジデザイン",
    "lace-up design": "レースアップデザイン",
    "lamb nappa lining": "ラムナッパライニング",
    "large flap pocket on the back": "バックに大きめのフラップポケット",
    "layered heel": "レイヤードヒール",
    "leather and chain shoulder/crossbody strap": "レザー&チェーンのショルダー/クロスボディストラップ",
    "leather and grosgrain lining": "レザー&グログランライニング",
    "leather and technical nylon upper": "レザー&テクニカルナイロンのアッパー",
    "leather buckle with snap button": "スナップボタン付きレザーバックル",
    "leather cord with cassandre logo at center": "中央にCassandreロゴ入りレザーコード",
    "leather details": "レザーディテール",
    "leather flag marquetry motif": "レザーのフラッグ象嵌モチーフ",
    "leather tab closure embellished with cassandre": "Cassandre装飾のレザータブ留め",
    "leather tab closure with cassandre decoration": "Cassandre装飾のレザータブ留め",
    "leather tab closure with cassandre detail": "Cassandreディテールのレザータブ留め",
    "leather trims": "レザートリム",
    "leather-covered handle to carry by hand or on the shoulder": "手持ち・肩掛け対応のレザー覆いハンドル",
    "leopard print": "レオパードプリント",
    "lightweight and compact design": "軽量&コンパクトなデザイン",
    "lightweight and flexible eva midsole": "軽量&柔軟なEVAミッドソール",
    "lightweight and spacious design": "軽量&ゆとりのあるデザイン",
    "lightweight cotton poplin": "軽量コットンポプリン",
    "lightweight crinkled fabric with layered structure": "レイヤード構造の軽量クリンクル素材",
    "lightweight fine-knit merino wool": "軽量な細編みメリノウール",
    "lightweight poplin": "軽量ポプリン",
    "lightweight ribbed knit": "軽量リブニット",
    "lightweight ribbed stretch knit": "軽量リブストレッチニット",
    "lightweight striped cotton fabric": "軽量なストライプコットン素材",
    "lightweight suede lambskin with contrasting nappa leather inserts": "コントラストのナッパレザーインサート付き軽量スエードラムスキン",
    "lined design": "ライニング仕様デザイン",
    "loewe logo embossed in silver-tone finish": "シルバートーン仕上げのエンボスロエベロゴ",
    "logo embroidery on the front": "フロントにロゴ刺繍",
    "logo label at the back": "バックにロゴラベル",
    "logo lettering on the temples": "テンプルにロゴレタリング",
    "logo lettering print with embroidery on the front": "フロントにロゴレタリングプリント&刺繍",
    "logo patch on the back": "バックにロゴパッチ",
    "logo patch on the front": "フロントにロゴパッチ",
    "logo plaque on the front": "フロントにロゴプレート",
    "long chain strap for versatile carry": "多様な持ち方ができるロングチェーンストラップ",
    "long length": "ロング丈",
    "loop with cassandre logo": "Cassandreロゴ入りループ",
    "made in certified cotton": "認証コットン製",
    "magnetic snap closure": "マグネットスナップ留め",
    "magnetic snap-button closure": "マグネットスナップボタン留め",
    "main zip compartment": "メインジップコンパートメント",
    "metal anagram logo on the front": "フロントにメタルアナグラムロゴ",
    "metal color: palladium": "メタルカラー：パラジウム",
    "metal feet": "メタル脚部金具",
    "metal hardware": "メタル金具",
    "metal logo": "メタルロゴ",
    "metal-free tanned leather": "メタルフリーなめしレザー",
    "metallic logo": "メタリックロゴ",
    "micro-check lining": "マイクロチェックのライニング",
    "micro-check lining on the button placket": "ボタン前立てにマイクロチェックのライニング",
    "mid-rise": "ミッドライズ",
    "mid-rise tailored waist": "テーラードのミッドライズウエスト",
    "minimal silhouette": "ミニマルなシルエット",
    "minimal, graphic trapeze-shaped silhouette with central folded panel detailing": "中央に折りパネルディテールのミニマルなトラペーズ型シルエット",
    "minimal, graphic trapezoid shape with leather panels and a central fold": "レザーパネルと中央の折りのミニマルな台形シェイプ",
    "modern and lightweight design": "モダン&軽量なデザイン",
    "modern, lightweight design to carry by hand": "手持ち用のモダン&軽量なデザイン",
    "moncler logo and branded details": "モンクレールロゴ&ブランドディテール",
    "moncler logo on the tongue and sides": "タンとサイドにモンクレールロゴ",
    "multi-wrap design in metal-free tanned leather cords": "メタルフリーなめしレザーコードのマルチラップデザイン",
    "multicolour graphic marquetry design": "マルチカラーのグラフィック象嵌デザイン",
    "multicolour graphic motifs created using the intarsia technique": "インターシャ技法によるマルチカラーグラフィックモチーフ",
    "multiple card slots": "複数のカードスロット",
    "multiple external zip pockets": "外側に複数のジップポケット",
    "nappa lambskin lining": "ナッパラムスキンライニング",
    "nylon lenses": "ナイロンレンズ",
    "off-the-shoulder design": "オフショルダーデザイン",
    "one back zip pocket": "バックにジップポケット1つ",
    "one card slot": "カードスロット1つ",
    "one coin pocket": "コインポケット1つ",
    "one external back zip pocket and two internal open pockets": "バック外側にジップポケット1つ、内側にオープンポケット2つ",
    "one external zip pocket": "外側にジップポケット1つ",
    "one external zip pocket at the back": "バック外側にジップポケット1つ",
    "one external zip pocket on the back": "バック外側にジップポケット1つ",
    "one flat card pocket": "フラットカードポケット1つ",
    "one flat interior pocket": "内側にフラットポケット1つ",
    "one flat pocket": "フラットポケット1つ",
    "one front zip pocket": "フロントにジップポケット1つ",
    "one internal card slot": "内側にカードスロット1つ",
    "one internal pocket": "内側にポケット1つ",
    "one internal welt pocket": "内側にウェルトポケット1つ",
    "one internal zipped pocket": "内側にジップポケット1つ",
    "one large padded flat pocket": "大きめのパディング入りフラットポケット1つ",
    "one main compartment closed with magnetic closure": "マグネット留めのメインコンパートメント1つ",
    "one open pocket": "オープンポケット1つ",
    "one open pocket under the flap": "フラップ下にオープンポケット1つ",
    "one rear external zip pocket and one internal slip pocket": "バック外側にジップポケット1つ、内側にスリップポケット1つ",
    "one rear flat pocket": "バックにフラットポケット1つ",
    "one rear pocket": "バックにポケット1つ",
    "one rear slip pocket": "バックにスリップポケット1つ",
    "one removable logo zip pouch": "取り外し可能なロゴ入りジップポーチ1つ",
    "one removable zip pouch": "取り外し可能なジップポーチ1つ",
    "one zip compartment": "ジップコンパートメント1つ",
    "one zip pocket": "ジップポケット1つ",
    "ortholite insole": "Ortholiteインソール",
    "ortholite insole for breathability and long-lasting cushioning": "通気性&長持ちするクッション性のOrtholiteインソール",
    "ortholite insole for breathable, long-lasting cushioning": "通気性&長持ちするクッション性のOrtholiteインソール",
    "oversized inlaid logo": "オーバーサイズの象嵌ロゴ",
    "oxidized nickel metal parts": "酸化ニッケル仕上げのメタルパーツ",
    "padded design": "パディング入りデザイン",
    "padded design with magnetic button closure": "マグネットボタン留めのパディング入りデザイン",
    "padded shoulders and four-button cuffs": "パディング入りショルダー、袖口にボタン4つ",
    "padded shoulders with epaulettes and zip cuffs": "エポレット付きパディングショルダー、ジップ付き袖口",
    "palladium-finish metal anagram detail": "パラジウム仕上げのメタルアナグラムディテール",
    "palladium-tone metal anagram detail": "パラジウムトーンのメタルアナグラムディテール",
    "patch chest pocket": "胸パッチポケット",
    "patch chest pockets": "胸パッチポケット",
    "patch pockets": "パッチポケット",
    "pebbled leather with oversized quilted detailing": "オーバーサイズのキルティングディテール入りペブルレザー",
    "pleated detail on the elbows": "エルボーにプリーツディテール",
    "pointed collar with classic double lapels": "クラシックなダブルラペル付きポインテッドカラー",
    "pressed crease on the front and back": "フロント&バックにプレスクリース",
    "pressed open collar": "プレス仕上げのオープンカラー",
    "protective knee-high design": "保護性のあるニーハイデザイン",
    "protective metal feet on the base": "底にメタル脚部金具",
    "push-release metal buckle with engraved logo": "刻印ロゴ入りプッシュリリース式メタルバックル",
    "quilted check stitching": "チェックのキルティングステッチ",
    "quilted design": "キルティングデザイン",
    "quilted matelasse stitching": "マトラッセキルティングステッチ",
    "quilted stitching": "キルティングステッチ",
    "quilted stitching pattern": "キルティングステッチ柄",
    "raffia and vegetable-tanned leather construction": "ラフィア&植物タンニンなめしレザー仕立て",
    "rear logo patch with embossed double l": "バックにエンボスのダブルLロゴパッチ",
    "rectangular base feet": "長方形のベース脚部",
    "rectangular design": "長方形デザイン",
    "rectangular design with bridge": "ブリッジ付き長方形デザイン",
    "refined leather details": "洗練されたレザーディテール",
    "regular fit and length": "レギュラーフィット&丈",
    "regular fit and standard length": "レギュラーフィット&標準丈",
    "regular fit with midi length": "ミディ丈のレギュラーフィット",
    "regular fit with short design": "ショートデザインのレギュラーフィット",
    "regular fit, short length": "レギュラーフィット、ショート丈",
    "regular length": "レギュラー丈",
    "relaxed cut": "リラックスカット",
    "relaxed fit with a loose cut": "ルーズカットのリラックスフィット",
    "relaxed fit with standard length": "標準丈のリラックスフィット",
    "relaxed fit, cropped cut": "リラックスフィット、クロップドカット",
    "relaxed fit, short length": "リラックスフィット、ショート丈",
    "relaxed fit, standard length": "リラックスフィット、標準丈",
    "removable and adjustable shoulder strap with swivel clasps": "スイベルクラスプ付き取り外し&調整可能なショルダーストラップ",
    "removable and adjustable strap with swivel hooks": "スイベルフック付き取り外し&調整可能なストラップ",
    "removable chain strap": "取り外し可能なチェーンストラップ",
    "removable embossed leather double l tag with hidden bottle opener charm": "隠しボトルオープナーチャーム付き取り外し可能なエンボスレザーダブルLタグ",
    "removable embossed leather double l with hidden bottle-opener charm": "隠しボトルオープナーチャーム付き取り外し可能なエンボスレザーダブルL",
    "removable gold-tone chain with logo detail": "ロゴディテール付き取り外し可能なゴールドトーンチェーン",
    "removable internal pouch with mirror": "ミラー付き取り外し可能な内側ポーチ",
    "removable key ring": "取り外し可能なキーリング",
    "removable leather pouch": "取り外し可能なレザーポーチ",
    "removable mirror": "取り外し可能なミラー",
    "removable pouch": "取り外し可能なポーチ",
    "removable shoulder straps": "取り外し可能なショルダーストラップ",
    "removable shoulder straps and backpack straps": "取り外し可能なショルダーストラップ&バックパックストラップ",
    "removable wrist strap": "取り外し可能なリストストラップ",
    "removable zip-fastened pouch": "取り外し可能なジップ留めポーチ",
    "removable zipped pouch": "取り外し可能なジップポーチ",
    "reversible design": "リバーシブルデザイン",
    "reversible design for versatile styling": "スタイリングの幅が広がるリバーシブルデザイン",
    "ribbed hem": "リブ仕立ての裾",
    "ribbed jersey": "リブジャージー",
    "ribbed neck and armholes with rolled jersey details": "ロールジャージーディテールのリブ仕立てのネック&アームホール",
    "round metal plaque with engraved saint laurent logo on the insole": "インソールにサンローランロゴ刻印入りラウンドメタルプレート",
    "round metal saint laurent plaque engraved on the insole": "インソールに刻印入りラウンドメタルサンローランプレート",
    "round neck": "ラウンドネック",
    "rounded hem shorter at the front": "フロントが短めのラウンドヘム",
    "ruched upper embellished with ysl initials in rhinestones": "ラインストーンのYSLイニシャルを施したシャーリングアッパー",
    "saint laurent signature engraved on the temples": "テンプルにサンローランのシグネチャー刻印",
    "seam pockets": "シームポケット",
    "self-tie bow beneath the bust on the front": "フロントのバスト下に結び目のリボン",
    "short handle / removable shoulder strap / crossbody strap": "ショートハンドル/取り外し可能なショルダーストラップ/クロスボディストラップ",
    "short length": "ショート丈",
    "short style with regular fit": "レギュラーフィットのショートスタイル",
    "short, wide sleeves": "幅広の半袖",
    "shoulder or hand carry option": "肩掛けまたは手持ちが可能",
    "side gussets": "サイドマチ",
    "side seam pockets": "サイドシームポケット",
    "signature geometric design with a cubic shape": "シグネチャーのキューブ型ジオメトリックデザイン",
    "single main internal compartment": "内側にメインコンパートメント1つ",
    "single-breasted with one-button closure": "ボタン1つのシングルブレスト留め",
    "six credit card slots": "カードスロット6つ",
    "slanted pockets": "斜めポケット",
    "sliding chain shoulder strap": "スライド式チェーンショルダーストラップ",
    "sliding chain strap": "スライド式チェーンストラップ",
    "sliding chain strap for crossbody wear": "クロスボディ用スライド式チェーンストラップ",
    "sliding chain strap for shoulder or crossbody wear": "肩掛け・クロスボディ用スライド式チェーンストラップ",
    "sliding chain strap, wearable on the shoulder or crossbody": "肩掛け・クロスボディ対応のスライド式チェーンストラップ",
    "sliding chain straps for shoulder carry": "肩掛け用スライド式チェーンストラップ",
    "sliding knot closure": "スライド式ノット留め",
    "sliding leather and chain strap": "スライド式レザー&チェーンストラップ",
    "slightly low waist with double belt loops": "ダブルベルトループのやや低めのウエスト",
    "slim fit, standard length": "スリムフィット、標準丈",
    "slim-fit carrot cut leg with single pleat and pressed crease": "シングルプリーツ&プレスクリースのスリムなキャロットカットレッグ",
    "small fit": "スモールフィット",
    "snap button": "スナップボタン",
    "soft nappa lambskin with chevron quilting": "シェブロンキルティングのソフトなナッパラムスキン",
    "soft shoulders and straight hem": "ソフトショルダー&ストレートヘム",
    "soft version": "ソフトバージョン",
    "soft, fluid design with drawstring closure and iconic knots": "ドローストリング留め&アイコニックなノットのソフトでしなやかなデザイン",
    "soft, roomy silhouette": "ソフトでゆとりのあるシルエット",
    "square adjustable buckle": "スクエアのアジャスタブルバックル",
    "square buckle and loop with cassandre logo": "Cassandreロゴ入りスクエアバックル&ループ",
    "stand collar": "スタンドカラー",
    "straight leg with single pleat and pressed crease": "シングルプリーツ&プレスクリースのストレートレッグ",
    "straight leg with triple pleat detail and pressed center crease": "トリプルプリーツ&中央プレスクリースのストレートレッグ",
    "stretch fabric lining": "ストレッチファブリックライニング",
    "structured handle": "構築的なハンドル",
    "structured shoulders with padded inserts": "パディングインサート付きの構築的なショルダー",
    "structured square design": "構築的なスクエアデザイン",
    "tailored fit": "テーラードフィット",
    "technical lace-up closure": "テクニカルなレースアップ留め",
    "technical mesh lining": "テクニカルメッシュライニング",
    "technical ripstop upper with technical inserts": "テクニカルインサート付きテクニカルリップストップアッパー",
    "ten card slots": "カードスロット10個",
    "textile insole": "テキスタイルインソール",
    "three internal card slots": "内側にカードスロット3つ",
    "three internal slip pockets": "内側にスリップポケット3つ",
    "tonal cassandre logo embroidery on the chest": "胸元にトーンオントーンのCassandreロゴ刺繍",
    "tonal embroidered logo on the chest": "胸元にトーンオントーンのロゴ刺繍",
    "tonal front logo": "トーンオントーンのフロントロゴ",
    "tonal suede lining": "トーンオントーンのスエードライニング",
    "tone-on-tone cassandre embroidery on chest": "胸元にトーンオントーンのCassandre刺繍",
    "tone-on-tone logo embroidery on the chest": "胸元にトーンオントーンのロゴ刺繍",
    "tone-on-tone rear logo patch": "バックにトーンオントーンのロゴパッチ",
    "tone-on-tone suede lining": "トーンオントーンのスエードライニング",
    "tone-on-tone three-button front placket": "トーンオントーンのボタン3つのフロント前立て",
    "top flap with magnetic button closure": "マグネットボタン留めのトップフラップ",
    "top opening with cassandre hook fastening": "Cassandreフック留めのトップ開口",
    "top opening with hook closure and leather tab with cassandre logo": "フック留めのトップ開口、Cassandreロゴ入りレザータブ",
    "toron top handle": "トロンのトップハンドル",
    "tpu heel stabiliser for enhanced support": "サポート力を高めるTPUヒールスタビライザー",
    "tpu sole with eva cushioning": "EVAクッション付きTPUソール",
    "tpu sole with eva padding": "EVAパディング付きTPUソール",
    "tpu spoiler": "TPUスポイラー",
    "tpu welt": "TPUウェルト",
    "translucent square, oversized injected frame": "半透明のスクエア、オーバーサイズの射出成形フレーム",
    "twelve card slots": "カードスロット12個",
    "twisted construction with draping": "ドレープのねじれ仕立て",
    "two back welt pockets with button": "バックにボタン付きウェルトポケット2つ",
    "two card slots": "カードスロット2つ",
    "two central compartments": "中央にコンパートメント2つ",
    "two concealed side pockets and two buttoned back welt pockets": "隠しサイドポケット2つ、バックにボタン付きウェルトポケット2つ",
    "two flap and button chest pockets": "ボタン付きフラップの胸ポケット2つ",
    "two flap pockets at the back": "バックにフラップポケット2つ",
    "two flap pockets with reinforced stitching detail": "補強ステッチディテール付きフラップポケット2つ",
    "two flat pockets": "フラットポケット2つ",
    "two flat top handles": "フラットなトップハンドル2つ",
    "two front flap welt pockets": "フロントにフラップウェルトポケット2つ",
    "two front flap welt pockets and one chest pocket": "フロントにフラップウェルトポケット2つ、胸ポケット1つ",
    "two front slant pockets, two back welt pockets": "フロントに斜めポケット2つ、バックにウェルトポケット2つ",
    "two front welt pockets with flap and one chest welt pocket": "フロントにフラップ付きウェルトポケット2つ、胸元にウェルトポケット1つ",
    "two front zip pockets": "フロントにジップポケット2つ",
    "two front zip pockets, one flap pocket with snap button, and one chest zip pocket": "フロントにジップポケット2つ、スナップボタン付きフラップポケット1つ、胸元にジップポケット1つ",
    "two internal compartments": "内側にコンパートメント2つ",
    "two internal open pockets": "内側にオープンポケット2つ",
    "two internal slip pockets": "内側にスリップポケット2つ",
    "two slip pockets": "スリップポケット2つ",
    "two small padded flat pockets": "小さめのパディング入りフラットポケット2つ",
    "two top handles with adjustable straps": "アジャスタブルストラップ付きトップハンドル2つ",
    "two-tone anagram embroidery on the chest": "胸元にツートーンのアナグラム刺繍",
    "two-tone embossed and printed logo inspired by the loewe archives": "ロエベのアーカイブにインスパイアされたツートーンのエンボス&プリントロゴ",
    "unlined garment": "ライニングなし仕様",
    "upper in nubuck, suede and knit": "ヌバック&スエード&ニット素材アッパー",
    "v-neckline": "Vネックライン",
    "vegetable-tanned leather details": "植物タンニンなめしレザーディテール",
    "vertical welt pockets with snap buttons": "スナップボタン付き縦型ウェルトポケット",
    "vibram megagrip rubber outsole": "Vibram Megagripラバーアウトソール",
    "vibram megagrip rubber outsole for enhanced traction and slip resistance": "グリップ力&耐滑性を高めるVibram Megagripラバーアウトソール",
    "vibram megagrip rubber tread for grip and traction": "グリップ力のVibram Megagripラバートレッド",
    "vibram rubber outsole": "Vibramラバーアウトソール",
    "vibram rubber outsole for traction and durability": "グリップ力&耐久性のVibramラバーアウトソール",
    "viscose and cotton lining": "ビスコース&コットンライニング",
    "visible stitching details": "見えるステッチディテール",
    "water-repellent reinforced toe": "撥水補強トゥ",
    "water-repellent toe cap": "撥水トゥキャップ",
    "waterproof": "防水",
    "waterproof and water-repellent gore-tex membrane": "防水&撥水のGORE-TEXメンブレン",
    "waterproof construction": "防水仕立て",
    "waterproof design": "防水デザイン",
    "waterproof gore-tex membrane": "防水のGORE-TEXメンブレン",
    "wear it on the shoulder or crossbody": "肩掛けまたはクロスボディで着用可能",
    "wear it on the shoulder or crossbody with adjustable strap": "アジャスタブルストラップで肩掛け・クロスボディ対応",
    "welt chest pocket and one internal welt pocket": "胸元にウェルトポケット、内側にウェルトポケット1つ",
    "wide leg with double pleat": "ダブルプリーツのワイドレッグ",
    "wrap silhouette": "ラップシルエット",
    "wrap-style cut": "ラップスタイルカット",
    "wrap-style front closure": "ラップスタイルのフロント留め",
    "zip closure with articulated pull tab": "可動式プルタブ付きジップ留め",
    "zip closure with articulated puller": "可動式プラー付きジップ留め",
    "zip closure with calfskin puller": "カーフスキンのプラー付きジップ留め",
    "zip closure with two leather pull tabs": "レザープルタブ2つ付きジップ留め",
    "zip coin compartment with leather pull": "レザープル付きジップコインコンパートメント",
    "zip coin pocket with leather pull tab": "レザープルタブ付きジップコインポケット",
    "zip-around and snap-button closure": "ジップアラウンド&スナップボタン留め",
})

# Fifth batch: a 99-item round4 selection (Moncler/Stone Island/Kenzo/
# Paraboot) pulled in down-jacket and technical-outerwear vocabulary
# (garment-dyed, Compass badge, ripstop) the earlier batches never saw.
_ENGLISH_BULLET_TRANSLATIONS.update({
    "horizontal quilting": "横型キルティング",
    "adjustable and removable leather shoulder strap": "アジャスタブル&取り外し可能なレザーショルダーストラップ",
    "adjustable cropped hem with drawstring": "ドローストリングで調整可能なクロップドヘム",
    "adjustable cuffs": "アジャスタブルな袖口",
    "adjustable cuffs with snap button": "スナップボタンで調整可能な袖口",
    "adjustable cuffs with snap buttons": "スナップボタンで調整可能な袖口",
    "adjustable elasticated cuffs": "ゴム仕立てで調整可能な袖口",
    "adjustable hood": "アジャスタブルなフード",
    "adjustable hood with elastic drawstring": "ゴム仕立てのドローストリングで調整可能なフード",
    "adjustable nylon webbing shoulder strap": "アジャスタブルなナイロンウェビングショルダーストラップ",
    "adjustable padded hood": "パディング入りアジャスタブルフード",
    "adjustable snap-button cuffs": "スナップボタンで調整可能な袖口",
    "back flap pockets with hidden snap button": "隠しスナップボタン付きバックフラップポケット",
    "bellows cargo pockets with flap and hidden snap buttons": "フラップ&隠しスナップボタン付きベローズカーゴポケット",
    "bellows cargo pockets with snap-button flap closures": "スナップボタンフラップ留めのベローズカーゴポケット",
    "breathable ortholite insole": "通気性のあるOrtholiteインソール",
    "button and zip-fly closure": "ボタン&ジップフライ留め",
    "carbon fiber between midsole and tread": "ミッドソールとトレッドの間にカーボンファイバー",
    "cargo pocket with vertical zip and snap button pocket with tool pocket": "縦型ジップのカーゴポケット、スナップボタン&ツールポケット付き",
    "chest pocket with snap button": "スナップボタン付き胸ポケット",
    "chest pocket with snap-button closure": "スナップボタン留めの胸ポケット",
    "clean, versatile design": "すっきりとした万能なデザイン",
    "compass logo label on the back": "バックにコンパスロゴラベル",
    "compass logo patch on the chest": "胸元にコンパスロゴパッチ",
    "compass logo patch on the front": "フロントにコンパスロゴパッチ",
    "compass logo patch on the sleeve": "袖にコンパスロゴパッチ",
    "concealed front zip closure with snap-button storm flap": "スナップボタン付きストームフラップの隠しフロントジップ留め",
    "concealed zip pockets": "隠しジップポケット",
    "contrasting embroidered logo lettering on the chest": "胸元にコントラストのロゴレタリング刺繍",
    "contrasting embroidered logo lettering print on the chest": "胸元にコントラストのロゴレタリング刺繍プリント",
    "contrasting logo print on the chest and back": "胸元&バックにコントラストのロゴプリント",
    "corduroy collar": "コーデュロイの襟",
    "crafted from lightweight iridescent nylon": "軽量なイリデセントナイロン素材",
    "crafted from premium cotton": "上質なコットン素材",
    "cropped hem adjustable with drawstring": "ドローストリングで調整可能なクロップドヘム",
    "cropped silhouette with protective design": "プロテクティブなクロップドシルエット",
    "cuffs": "袖口",
    "curved front pockets with coin pocket": "コインポケット付きカーブフロントポケット",
    "detachable hood": "取り外し可能なフード",
    "double-layer hood with drawstring": "ドローストリング付きダブルレイヤーフード",
    "down and feather padding": "ダウン&フェザーパディング",
    "down filling": "ダウン中綿",
    "down padding": "ダウンパディング",
    "down-filled": "ダウン入り",
    "down-filled padding": "ダウン入りパディング",
    "down-padded front panel": "ダウンパディングのフロントパネル",
    "elastic cuffs and hem with drawstring and cord stopper": "ドローストリング&コードストッパー付きゴム仕立ての袖口と裾",
    "elasticated drawstring waistband": "ゴム仕立てのドローストリングウエストバンド",
    "elasticated hem": "ゴム仕立ての裾",
    "elasticated inner cuffs": "ゴム仕立ての内側袖口",
    "elasticated ribbed hem": "ゴム仕立てのリブ裾",
    "elasticated waist with drawstring": "ドローストリング付きゴム仕立てウエスト",
    "elasticated waistband with internal drawstring and zip fly": "内側ドローストリング&ジップフライ付きゴム仕立てウエストバンド",
    "embroidered moncler logo on the back with tricolor detail": "バックにトリコロールディテール付きモンクレールロゴ刺繍",
    "embroidered moncler logo patch on the chest": "胸元にモンクレールロゴ刺繍パッチ",
    "essential and functional contemporary utility design": "本質的で機能的なコンテンポラリーユーティリティデザイン",
    "fixed hood": "固定式フード",
    "flap patch chest pockets": "フラップ付き胸パッチポケット",
    "front closure with double-slider zip and snap button": "ダブルスライダージップ&スナップボタンのフロント留め",
    "front double zip closure": "フロントダブルジップ留め",
    "front double-zip closure": "フロントダブルジップ留め",
    "front gusset pocket with horizontal zip": "横型ジップ付きフロントガゼットポケット",
    "front kangaroo pocket divided at the center": "中央で分かれたフロントカンガルーポケット",
    "front logo patch": "フロントにロゴパッチ",
    "front pockets with snap-button closure": "スナップボタン留めのフロントポケット",
    "front snap-button closure": "フロントスナップボタン留め",
    "front two-way zip closure": "フロント両方向ジップ留め",
    "functional contemporary utility-inspired design": "機能的なコンテンポラリーユーティリティデザイン",
    "garment-dyed design": "ガーメントダイデザイン",
    "garment-dyed finish": "ガーメントダイ仕上げ",
    "garment-dyed with 'old' effect for a slightly worn, three-dimensional look": "使い込んだような立体感のある「オールド」加工のガーメントダイ",
    "garment-dyed with 'old' treatment for a slightly worn, three-dimensional look": "使い込んだような立体感のある「オールド」加工のガーメントダイ",
    "garment-dyed with marbled effect and water-repellent treatment": "マーブル加工&撥水加工のガーメントダイ",
    "garment-dyed with the exclusive ‘old’ treatment for a subtly faded, dimensional look": "微妙なフェード感と立体感のある独自の「オールド」加工のガーメントダイ",
    "glossy finish": "グロッシー仕上げ",
    "high collar with double-slider zip": "ダブルスライダージップ付きハイカラー",
    "high neck with front buttons": "フロントボタン付きハイネック",
    "hood with adjustable drawstring": "アジャスタブルなドローストリング付きフード",
    "hood with elasticated drawstring and cord lock": "ゴム仕立てのドローストリング&コードロック付きフード",
    "hood with elasticated trim and tonal logo band detail": "ゴム仕立てのトリム&トーンオントーンのロゴバンドディテール付きフード",
    "iconic stone island badge on the sleeve": "袖にアイコニックなストーンアイランドバッジ",
    "iconic tricolour detail": "アイコニックなトリコロールディテール",
    "integrated hood with protective high neck": "プロテクティブなハイネック一体型フード",
    "interior smartphone pocket": "内側にスマートフォンポケット",
    "internal drawstring waist": "内側にドローストリングウエスト",
    "internal pocket with compass logo embroidery": "コンパスロゴ刺繍入り内側ポケット",
    "internal smartphone pocket": "内側にスマートフォンポケット",
    "internal snap-button pocket": "内側にスナップボタン付きポケット",
    "kangaroo pocket on the front": "フロントにカンガルーポケット",
    "lace-up design with tpu spoiler": "TPUスポイラー付きレースアップデザイン",
    "leg construction with panels": "パネル仕立てのレッグ",
    "light down padding": "軽めのダウンパディング",
    "lightweight padding for optimal comfort": "快適性を高める軽量パディング",
    "lined hood with fixed elastic drawstring": "固定式ゴム仕立てドローストリング付きライニングフード",
    "logo patch": "ロゴパッチ",
    "logo patch on the chest": "胸元にロゴパッチ",
    "logo patch on the sleeve": "袖にロゴパッチ",
    "logo tag on the side": "サイドにロゴタグ",
    "long sleeves, one featuring a compass logo label": "長袖、片袖にコンパスロゴラベル",
    "long sleeves, one featuring a flap pocket and logo patch": "長袖、片袖にフラップポケット&ロゴパッチ",
    "long sleeves, one featuring the compass logo badge": "長袖、片袖にコンパスロゴバッジ",
    "long sleeves, one with a patch pocket featuring the compass logo badge": "長袖、片袖にコンパスロゴバッジ入りパッチポケット",
    "long sleeves, one with compass logo badge on the left sleeve": "長袖、左袖にコンパスロゴバッジ",
    "long sleeves, one with compass logo label": "長袖、片袖にコンパスロゴラベル",
    "long sleeves, one with tonal ghost logo patch": "長袖、片袖にトーンオントーンのGhostロゴパッチ",
    "long sleeves, one with tone-on-tone ghost logo patch": "長袖、片袖にトーンオントーンのGhostロゴパッチ",
    "longue saison nylon lining": "Longue Saisonナイロンライニング",
    "made in romania": "ルーマニア製",
    "maxi archive graphic print on the back": "バックにマキシアーカイブグラフィックプリント",
    "mesh insole with waterproof membrane": "防水メンブレン付きメッシュインソール",
    "metallic finish": "メタリック仕上げ",
    "micro ripstop construction": "マイクロリップストップ仕立て",
    "mid-weight, garment-dyed finish": "ミッドウェイト、ガーメントダイ仕上げ",
    "moncler logo patch applied on the back": "バックにモンクレールロゴパッチ",
    "moncler logo patch on the chest": "胸元にモンクレールロゴパッチ",
    "moncler logo patch on the left sleeve": "左袖にモンクレールロゴパッチ",
    "moncler logo patch on the sleeve": "袖にモンクレールロゴパッチ",
    "nubuck and microfiber by moncler": "モンクレールのヌバック&マイクロファイバー素材",
    "nylon laque lining": "ナイロンラッカーライニング",
    "one rear snap-button pocket": "バックにスナップボタン付きポケット1つ",
    "one with compass logo badge": "片方にコンパスロゴバッジ",
    "one with pocket and logo patch": "片方にポケット&ロゴパッチ",
    "one zip patch pocket on the left leg": "左脚にジップパッチポケット1つ",
    "packable construction": "コンパクトに収納可能な仕立て",
    "packaway detachable hood concealed inside the collar": "襟の内側に収納可能な取り外し式フード",
    "packaway hood concealed inside the collar": "襟の内側に収納可能なフード",
    "patch chest pockets with flap and snap button": "フラップ&スナップボタン付き胸パッチポケット",
    "patch on the left arm with the iconic logo": "左腕にアイコニックなロゴ入りパッチ",
    "polo-style collar with front buttons": "フロントボタン付きポロスタイルカラー",
    "polyurethane coating": "ポリウレタンコーティング",
    "printed logo on the chest": "胸元にロゴプリント",
    "quilted lacquered nylon front panel with lightweight padding": "軽量パディング付きキルティングラッカーナイロンのフロントパネル",
    "raglan sleeves": "ラグランスリーブ",
    "rear flap pockets": "バックにフラップポケット",
    "rear pocket with fixed flap and snap-button closure": "固定式フラップ&スナップボタン留めのバックポケット",
    "regular fit with a boxy waist and structured shoulders": "ボクシーなウエスト、構築的なショルダーのレギュラーフィット",
    "removable adjustable drawstring hood": "取り外し&調整可能なドローストリングフード",
    "removable and adjustable hood": "取り外し&調整可能なフード",
    "removable drawstring hood": "取り外し可能なドローストリングフード",
    "removable hood": "取り外し可能なフード",
    "removable leather handle": "取り外し可能なレザーハンドル",
    "removable nylon tape strap": "取り外し可能なナイロンテープストラップ",
    "removable stone island compass patch on the left sleeve": "左袖に取り外し可能なストーンアイランドコンパスパッチ",
    "removable vest-style lining with fabric patch on the chest and two snap-button pockets": "胸元にファブリックパッチ、スナップボタン付きポケット2つの取り外し可能なベストスタイルライニング",
    "rib insert on the inner neckline with overlock stitching on the outer neckline edge": "内側ネックラインにリブインサート、外側ネックラインの縁にオーバーロックステッチ",
    "rib-knit sleeves, back and trims": "リブニットの袖・バック・トリム",
    "rib-knit virgin wool construction": "リブニットのバージンウール仕立て",
    "ribbed crater collar": "リブ仕立てのクレーターカラー",
    "ribbed cuffs": "リブ仕立ての袖口",
    "ribbed neckline": "リブ仕立てのネックライン",
    "ripstop nylon lining": "リップストップナイロンライニング",
    "rubber logo patch on the sleeve": "袖にラバーのロゴパッチ",
    "shaped and padded hood with double drawstring adjustment": "ダブルドローストリング調整式の成形パディングフード",
    "short sleeves with ribbed trims": "リブ仕立てのトリムの半袖",
    "short sleeves, one featuring the moncler logo patch": "半袖、片袖にモンクレールロゴパッチ",
    "side pockets with snap-button closure": "スナップボタン留めのサイドポケット",
    "side snap-button pockets": "サイドにスナップボタン付きポケット",
    "side welt pockets": "サイドにウェルトポケット",
    "side zip pockets": "サイドにジップポケット",
    "slanted pockets and applied cargo pockets": "斜めポケット&カーゴポケット",
    "slanted pockets with hidden zip": "隠しジップ付き斜めポケット",
    "slanted pockets with internal tape reinforcement": "内側テープ補強付き斜めポケット",
    "slanted pockets with snap button and internal pocket": "スナップボタン&内側ポケット付き斜めポケット",
    "slanted side pocket with compass logo badge": "コンパスロゴバッジ付き斜めサイドポケット",
    "slub-effect cotton with a lightweight feel": "軽やかな質感のスラブ加工コットン",
    "small star embroidery below the left pocket": "左ポケット下に小さめのスター刺繍",
    "stone island badge": "ストーンアイランドバッジ",
    "stone island badge on the left cargo pocket": "左カーゴポケットにストーンアイランドバッジ",
    "stone island badge on the left sleeve": "左袖にストーンアイランドバッジ",
    "stone island badge on the sleeve": "袖にストーンアイランドバッジ",
    "stone island compass logo patch": "ストーンアイランドコンパスロゴパッチ",
    "stone island denim research badge on the back waistband": "バックウエストバンドにストーンアイランドDenim Researchバッジ",
    "stone island ghost badge on the left leg pocket": "左脚ポケットにストーンアイランドGhostバッジ",
    "stone island logo print on the chest": "胸元にストーンアイランドロゴプリント",
    "technical nylon lining": "テクニカルナイロンライニング",
    "terry lettering logo on the front": "フロントにテリー素材のレタリングロゴ",
    "tonal moncler logo patch on the chest": "胸元にトーンオントーンのモンクレールロゴパッチ",
    "tonal stitching": "トーンオントーンのステッチ",
    "tonal stitching and tonal compass logo label on the back": "バックにトーンオントーンのステッチ&コンパスロゴラベル",
    "two back pockets": "バックポケット2つ",
    "two chest patch pockets with flap and snap-button closure": "フラップ&スナップボタン留めの胸パッチポケット2つ",
    "two chest patch pockets with vertical zip fastening": "縦型ジップ留めの胸パッチポケット2つ",
    "two chest pockets": "胸ポケット2つ",
    "two concealed side zip pockets": "隠しサイドジップポケット2つ",
    "two front pockets with snap buttons": "スナップボタン付きフロントポケット2つ",
    "two front snap-button pockets": "スナップボタン付きフロントポケット2つ",
    "two large front flap pockets": "大きめのフロントフラップポケット2つ",
    "two welt pockets": "ウェルトポケット2つ",
    "two zip chest pockets": "胸元にジップポケット2つ",
    "two zip pockets": "ジップポケット2つ",
    "two-button front fastening": "ボタン2つのフロント留め",
    "two-way front zip closure": "フロント両方向ジップ留め",
    "two-way zip front fastening": "フロント両方向ジップ留め",
    "vertical pockets and two internal pockets": "縦型ポケット&内側ポケット2つ",
    "vertical pockets with fixed flap and zip closure": "固定式フラップ&ジップ留めの縦型ポケット",
    "vertical pockets with hidden zip": "隠しジップ付き縦型ポケット",
    "vertical welt pockets": "縦型ウェルトポケット",
    "vibram megagrip rubber compound outsole": "Vibram Megagripラバーコンパウンドアウトソール",
    "vibram megagrip rubber sole": "Vibram Megagripラバーソール",
    "water-repellent main fabric": "撥水加工のメイン素材",
    "webbing handles with leather grip": "レザーグリップ付きウェビングハンドル",
    "zip and button fastening": "ジップ&ボタン留め",
    "zip fastening": "ジップ留め",
    "zip pockets": "ジップポケット",
})

# labelsfashion.com round 1: short reusable bullet phrases from its own
# AI-generated product-copy style (a different vocabulary/tone from
# TheDoubleF's structured spec bullets, confirmed live).
_ENGLISH_BULLET_TRANSLATIONS.update({
    "1 patch pocket at chest": "胸元にパッチポケット1つ",
    "1 piped pocket at chest": "胸元にパイピングポケット1つ",
    "2 button single-breasted front": "シングルブレストの2つボタン",
    "2 slash pockets": "スラッシュポケット2つ",
    "4 button cuffs": "4つボタンの袖口",
    "4 stitch detailing": "4本ステッチディテール",
    "5-pocket design": "5ポケットデザイン",
    "7 snap front": "フロントスナップボタン7個",
    "adjustable buckle strap": "アジャスタブルバックルストラップ",
    "adjustable drawstrings": "調節可能なドローストリング",
    "adjustable neck latch": "調節可能なネックラッチ",
    "all-over geometric textured weave": "総柄のジオメトリック織り",
    "asymmetric hemline": "アシンメトリーな裾",
    "asymmetrical hemline adds visual interest": "アシンメトリーな裾がアクセントに",
    "attached hood": "取り外し不可のフード",
    "bb garderobe embroidered at right leg": "右脚にBB Garderobeの刺繍",
    "back vent with buttons": "ボタン付きバックベント",
    "balenciaga embroidered patch": "バレンシアガの刺繍パッチ",
    "balenciaga engraved buttons": "バレンシアガの刻印ボタン",
    "beige color": "ベージュカラー",
    "beige rubber sole": "ベージュのラバーソール",
    "belt loops at waist": "ウエストにベルトループ",
    "black color": "ブラックカラー",
    "black emblem on chest": "胸元にブラックのエンブレム",
    "black leather material": "ブラックレザー素材",
    "black leather upper": "ブラックレザーのアッパー",
    "black logo badge": "ブラックのロゴバッジ",
    "black logo text": "ブラックのロゴ文字",
    "black shade": "ブラック系カラー",
    "black sole": "ブラックソール",
    "black upper body": "アッパーはブラック",
    "blue and white stripes": "ブルー×ホワイトのストライプ",
    "borsaavenue intr. 15/avenue/black-vintage sil-bl": "アヴェニュー イントレチャート バッグ ブラックヴィンテージシルバー",
    "bow detail on toe": "つま先にリボンディテール",
    "boxy relaxed silhouette": "ボクシーなリラックスシルエット",
    "brand logo on heel": "ヒールにブランドロゴ",
    "brand logo on side": "サイドにブランドロゴ",
    "brand name on temples": "テンプルにブランド名",
    "brand patch on sleeve": "袖にブランドパッチ",
    "brown shade": "ブラウン系カラー",
    "button closure front": "フロントボタン留め",
    "button closure on pockets": "ポケットにボタン留め",
    "button cuffs": "ボタン付き袖口",
    "button-down front": "ボタンダウンフロント",
    "button-up front": "フロントボタンアップ",
    "button-up front closure": "フロントボタンアップ留め",
    "buttoned back pocket": "バックポケットはボタン留め",
    "buttoned front": "フロントボタン留め",
    "buttoned rear pocket": "リアポケットはボタン留め",
    "buttoned side pockets": "サイドポケットはボタン留め",
    "buttoned sleeves": "袖はボタン留め",
    "casual slip-on style": "カジュアルなスリッポンスタイル",
    "casual style": "カジュアルスタイル",
    "casual yet elegant style": "カジュアルながらエレガントなスタイル",
    "chest logo patch": "胸元にロゴパッチ",
    "chest pocket on left": "左胸にポケット",
    "chunky rubber sole": "厚みのあるラバーソール",
    "cinched waistband": "絞られたウエストバンド",
    "clean front design": "すっきりとしたフロントデザイン",
    "closed toe style": "クローズドトゥスタイル",
    "collared neck": "襟付きネック",
    "collared neckline": "襟付きネックライン",
    "compact rectangular shape": "コンパクトな長方形シルエット",
    "compact size": "コンパクトサイズ",
    "concealed zip closure": "隠しジップ留め",
    "contrast between materials": "異素材のコントラスト",
    "contrasting beige laces": "コントラストのベージュレース",
    "contrasting chest pocket": "コントラストの胸ポケット",
    "contrasting inner lining": "コントラストの裏地",
    "crew neck design": "クルーネックデザイン",
    "crew neckline": "クルーネックライン",
    "crew neckline construction": "クルーネック仕立て",
    "crinkled texture": "クリンクル加工",
    "cropped length": "クロップド丈",
    "cuffed sleeves": "カフ付き袖",
    "cuffed wrists": "手首はカフ仕立て",
    "cursive logo print": "筆記体ロゴプリント",
    "dark color tone": "ダークトーンカラー",
    "dark shade": "ダーク系カラー",
    "dark tinted lenses": "ダークカラーのレンズ",
    "decorative button": "デコラティブボタン",
    "decorative pattern": "デコラティブパターン",
    "detailed lace hem": "レース仕立ての裾ディテール",
    "detailed stitching": "ディテールステッチ",
    "double-breasted front": "ダブルブレストフロント",
    "drawstring waistband": "ドローストリングウエストバンド",
    "elastic cuffed sleeves": "袖口はゴム仕立て",
    "elastic cuffs": "ゴム仕立ての袖口",
    "elastic waistband": "ゴム仕立てのウエストバンド",
    "embossed logo detail": "型押しロゴディテール",
    "embroidered chest logo": "胸元に刺繍ロゴ",
    "embroidered logo on chest": "胸元にロゴ刺繍",
    "embroidered patterns on legs": "脚部に刺繍柄",
    "embroidered sleeve detail": "袖に刺繍ディテール",
    "faded navy color": "フェード加工のネイビー",
    "flat front design": "フラットなフロントデザイン",
    "flat sole": "フラットソール",
    "flowing silhouette": "フローイングシルエット",
    "form-fitting style": "体にフィットするスタイル",
    "front printed text": "フロントにプリント文字",
    "front zipper closure": "フロントジップ留め",
    "front zipper closure with metallic finish": "メタリック仕上げのフロントジップ留め",
    "full front zipper": "フルフロントジップ",
    "full zip closure": "フルジップ留め",
    "full-length body coverage": "フルレングス丈",
    "full-rimmed design": "フルリムデザイン",
    "furry texture": "起毛素材",
    "gathered toe detailing": "つま先にギャザーディテール",
    "glossy black finish": "グロッシーなブラック仕上げ",
    "glossy pastel pink": "グロッシーなパステルピンク",
    "green embroidered logo": "グリーンの刺繍ロゴ",
    "green fabric": "グリーンの生地",
    "green textured fabric": "グリーンのテクスチャー生地",
    "high collar with dense shearling lining": "ムートン裏地付きのハイカラー",
    "high elastic waistband": "ハイウエストのゴム仕立て",
    "high stand-up collar": "ハイスタンドカラー",
    "high tops": "ハイトップ",
    "high-gloss upper finish": "グロッシー仕上げのアッパー",
    "high-neck collar": "ハイネックカラー",
    "high-waisted design": "ハイウエストデザイン",
    "hooded collar design": "フード付きカラーデザイン",
    "hooded design": "フード付きデザイン",
    "houndstooth pattern": "千鳥格子柄",
    "integrated hood design": "一体型フードデザイン",
    "knee-length design": "膝丈デザイン",
    "knee-length hem": "膝丈の裾",
    "knot-tied drawstrings": "結び目のドローストリング",
    "lace with ribbon accents": "リボンアクセント付きレース",
    "lace-up front with eyelets": "アイレット付きレースアップフロント",
    "large flap cargo pockets": "大きめのフラップ付きカーゴポケット",
    "layered hem detailing": "レイヤード仕立ての裾ディテール",
    "left chest pocket": "左胸にポケット",
    "light blue denim": "ライトブルーデニム",
    "light blue denim color": "ライトブルーデニムカラー",
    "light fabric": "ライトな生地",
    "light grey color": "ライトグレーカラー",
    "lightweight material": "軽量素材",
    "lightweight, slightly sheer material": "軽量でやや透け感のある素材",
    "logo on chest": "胸元にロゴ",
    "logo on left sleeve": "左袖にロゴ",
    "logo on the side": "サイドにロゴ",
    "logo patch on sleeve": "袖にロゴパッチ",
    "long sleeves with buttons": "ボタン付き長袖",
    "long sleeves with zipper detailing": "ジップディテール付き長袖",
    "long sleeves, fitted style": "フィットスタイルの長袖",
    "long-sleeve design": "長袖デザイン",
    "low stacked heel": "低めのスタックヒール",
    "low top design": "ローカットデザイン",
    "metal ring detail": "メタルリングディテール",
    "metallic accents": "メタリックアクセント",
    "metallic upper finish": "メタリック仕上げのアッパー",
    "mid-blue tonal color": "ミッドブルートーン",
    "minimal seaming": "ミニマルな縫い目",
    "minimalistic, streamlined silhouette": "ミニマルで洗練されたシルエット",
    "multiple cargo pockets": "複数のカーゴポケット",
    "navy blue color": "ネイビーカラー",
    "notched lapel": "ノッチドラペル",
    "notched lapel design": "ノッチドラペルデザイン",
    "orange and white logo": "オレンジ×ホワイトのロゴ",
    "oversized, relaxed fit": "オーバーサイズのリラックスフィット",
    "padded construction": "パディング仕立て",
    "padded insulation": "パディング入りの防寒仕様",
    "paneled design with visible seams": "縫い目が見えるパネルデザイン",
    "pink and white stripes": "ピンク×ホワイトのストライプ",
    "plain pattern": "無地",
    "pockets on sides": "サイドにポケット",
    "polished leather material": "艶やかなレザー素材",
    "printed logo on sleeve": "袖にロゴプリント",
    "prominent strap": "存在感のあるストラップ",
    "pull-on chelsea style": "プルオンのチェルシースタイル",
    "quilted texture": "キルティング加工",
    "raw hem finish": "切りっぱなしの裾仕上げ",
    "relaxed fit silhouette": "リラックスフィットのシルエット",
    "ribbed hemline": "リブ仕立ての裾",
    "ribbed knit fabric texture": "リブニット素材の風合い",
    "ripped knee details": "膝にダメージディテール",
    "round frame style": "ラウンドフレームスタイル",
    "round toe design": "ラウンドトゥデザイン",
    "rounded toe cap": "ラウンドトゥキャップ",
    "rounded toe design": "ラウンドトゥデザイン",
    "rounded toe shape": "ラウンドトゥ形状",
    "rubber outsole": "ラバーアウトソール",
    "seamless transition from body to hood": "ボディからフードへシームレスに続くデザイン",
    "short elbow-length sleeves": "肘丈の袖",
    "shoulder epaulettes": "肩にエポーレット",
    "side lace-up detailing": "サイドレースアップディテール",
    "side zip pockets positioned vertically": "縦向きのサイドジップポケット",
    "signature white stitch accents": "シグネチャーのホワイトステッチアクセント",
    "silver-tone zipper accents": "シルバートーンのジップアクセント",
    "simple design": "シンプルなデザイン",
    "single back pocket": "バックポケット1つ",
    "single chest pocket": "胸ポケット1つ",
    "single strap": "シングルストラップ",
    "single-breasted design": "シングルブレストデザイン",
    "single-breasted style": "シングルブレストスタイル",
    "sleek minimalist design": "スリークでミニマルなデザイン",
    "sleeve patch detail": "袖にパッチディテール",
    "sleeveless silhouette": "ノースリーブシルエット",
    "slightly oversized fit": "やや大きめのオーバーサイズフィット",
    "slightly wrinkled look": "ややシワ感のある見た目",
    "smooth fabric finish": "なめらかな生地の仕上げ",
    "smooth fabric texture": "なめらかな生地の質感",
    "smooth finish": "なめらかな仕上げ",
    "smooth finish fabric": "なめらかな仕上げの生地",
    "smooth leather finish": "なめらかなレザー仕上げ",
    "smooth leather texture": "なめらかなレザーの質感",
    "smooth leather zipper pull": "なめらかなレザーのジップ引き手",
    "smooth rounded toe": "なめらかなラウンドトゥ",
    "smooth texture": "なめらかな質感",
    "smooth, shiny texture": "なめらかで艶のある質感",
    "snap button fastening": "スナップボタン留め",
    "soft fabric": "柔らかな生地",
    "solid black color": "無地のブラック",
    "solid color": "無地",
    "solid color design": "無地デザイン",
    "solid upper fabric": "無地のアッパー生地",
    "split toe front seam": "つま先の割れ目シーム",
    "split-toe design": "スプリットトゥデザイン",
    "spread point collar": "スプレッドカラー",
    "standard collar": "スタンダードカラー",
    "standard fit": "スタンダードフィット",
    "star pattern on front": "フロントにスター柄",
    "stitched hem": "ステッチ入りの裾",
    "stitched welt around sole": "ソール周りにウェルトステッチ",
    "straight cut silhouette": "ストレートカットシルエット",
    "straight hem with side slits": "サイドスリット付きストレートヘム",
    "straight hemline": "ストレートヘムライン",
    "straight leg design": "ストレートレッグデザイン",
    "stripe details on sleeves": "袖にストライプディテール",
    "structured collar": "しっかりとした構築感のあるカラー",
    "structured trapezoidal design": "構築感のある台形シルエット",
    "sturdy rubber sole": "頑丈なラバーソール",
    "subtle brand logo": "さりげないブランドロゴ",
    "subtle drawstring detail": "さりげないドローストリングディテール",
    "subtle embroidered logo": "さりげない刺繍ロゴ",
    "subtle front pleats": "さりげないフロントプリーツ",
    "subtle sheen to fabric": "生地にさりげない光沢感",
    "subtle texture finish": "さりげないテクスチャー仕上げ",
    "suede accents": "スエードアクセント",
    "suede material": "スエード素材",
    "suede panel details": "スエードパネルディテール",
    "suitable for formal occasions": "フォーマルシーンにも対応",
    "suitable for layering": "レイヤードスタイルにも最適",
    "textured black leather material": "テクスチャー加工のブラックレザー素材",
    "textured leather exterior surface": "テクスチャー加工のレザー表面",
    "three-button placket": "3つボタンの前立て",
    "top zipper closure": "トップジップ留め",
    "two large front pockets": "大きめのフロントポケット2つ",
    "two-button closure": "2つボタン留め",
    "two-button front closure": "フロント2つボタン留め",
    "v-neckline design": "Vネックデザイン",
    "visible shearling trim along edges": "縁取りに見えるムートントリム",
    "white color": "ホワイトカラー",
    "white fabric": "ホワイトの生地",
    "wide cuffs": "幅広の袖口",
    "wide lapels": "幅広のラペル",
    "wrap design": "ラップデザイン",
    "zip-up closure": "ジップアップ留め",
    "zipper closure": "ジップ留め",
    "back logo print": "バックにロゴプリント",
    "back pull": "バックプル",
    "back stitched details": "バックにステッチディテール",
    "button closure at the back": "バックボタン留め",
    "central rear vent": "中央のバックベント",
    "concealed fly and button fastening": "隠しファスナーとボタン留め",
    "five-pocket trousers": "5ポケットパンツ",
    "fleece": "フリース素材",
    "fluid viscose gabardine": "しなやかなビスコースギャバジン素材",
    "four stitches at the back": "バックに4本ステッチ",
    "fully pleated": "総プリーツ",
    "knitted": "ニット素材",
    "large fit": "ラージフィット",
    "layered design": "レイヤードデザイン",
    "leather outsole and insole": "レザー素材のアウトソール・インソール",
    "mid-length": "ミディアム丈",
    "mid-waist": "ミッドウエスト",
    "notch lapel": "ノッチドラペル",
    "notched lapels": "ノッチドラペル",
    "pockets": "ポケット付き",
    "regular-fit": "レギュラーフィット",
    "small logo label": "小さめのロゴラベル",
    "snap cuffs": "スナップ留めの袖口",
    "straight-cut": "ストレートカット",
    "v-shaped neckline": "V字ネックライン",
    "washed denim": "ウォッシュド加工のデニム",
})

# labelsfashion.com round 1 continued: longer full-sentence "bullet"
# lines (this shop sometimes puts a second full marketing paragraph, not
# short discrete specs, after the first bullet separator).
_ENGLISH_BULLET_TRANSLATIONS.update({
    "a relaxed, oversized silhouette providing a casual and comfortable aesthetic. the combination of a solid upper and detailed lace hem adds a touch of elegance. the intricate lacework introduces a stylish contrast to the straightforward design": "リラックスしたオーバーサイズシルエットでカジュアルな着心地。無地のアッパーとレース仕立ての裾を組み合わせ、上品さをプラス。繊細なレース使いがシンプルなデザインに映えるコントラストを添えています。",
    "black leather derby shoes with a sleek design and rounded toe. the shoes feature a sturdy sole and detailed stitching along the upper": "スリークなデザインとラウンドトゥのブラックレザーダービーシューズです。丈夫なソールとアッパーの緻密なステッチが特徴です。",
    "blazer featuring a structured design with a classic two-button closure. it presents a sleek, modern look that complements formal and casual styles": "構築感のあるデザインとクラシックな2つボタン仕立てのブレザーです。フォーマル・カジュアル両方に映えるスリークでモダンな印象を演出します。",
    "blazer with a classic houndstooth pattern and a relaxed fit, featuring a notched lapel and two-button closure. ideal for both formal and semi-casual occasions": "クラシックな千鳥格子柄のリラックスフィットブレザーです。ノッチドラペルと2つボタン仕立てで、フォーマル・セミカジュアルどちらのシーンにも最適です。",
    "blouse featuring an oversized fit with a structured collar and button-up front. side lace-up detailing adds a unique touch to this classic design": "しっかりとした襟とフロントボタンを備えたオーバーサイズフィットのブラウスです。サイドのレースアップディテールがクラシックなデザインに個性を添えています。",
    "blouse with a glossy pastel pink finish, featuring long sleeves and a button-up design. the garment appears to have a slightly oversized fit and wide cuffs, adding a touch of elegance": "グロッシーなパステルピンク仕上げの長袖ブラウスで、フロントボタン仕様です。ややオーバーサイズのフィット感と幅広の袖口が上品さを添えています。",
    "blouse with a pointed collar and long sleeves, featuring a smooth texture and simple design": "ポインテッドカラーの長袖ブラウスで、なめらかな質感とシンプルなデザインが特徴です。",
    "bomber jacket with a sleek design featuring a high collar and ribbed cuffs. the jacket has a zip closure and side pockets": "ハイカラーとリブ仕立ての袖口を備えたスリークなデザインのボンバージャケットです。ジップ留めとサイドポケット付きです。",
    "bomber jacket with a relaxed fit featuring a high collar and front zipper closure. the jacket is adorned with a subtle logo on the chest and stripes along the sleeves": "ハイカラーとフロントジップ留めを備えたリラックスフィットのボンバージャケットです。胸元にさりげないロゴ、袖にストライプをあしらっています。",
    "cardholder crafted from textured black leather with signature white stitch accents. the sleek design features a top zip closure for secure storage": "テクスチャー加工のブラックレザーにシグネチャーのホワイトステッチをあしらったカードホルダーです。スリークなデザインでトップジップ留めのため収納も安心です。",
    "cargo pants with a contemporary design and utility pockets. these pants offer a relaxed fit and are crafted for versatile wear": "モダンなデザインとユーティリティポケットを備えたカーゴパンツです。リラックスフィットで様々なシーンに対応します。",
    "cargo pants with a relaxed fit featuring an elastic waistband and side pockets. stylish and functional detailing adds a touch of modern utility": "ゴム仕立てのウエストバンドとサイドポケットを備えたリラックスフィットのカーゴパンツです。スタイリッシュかつ機能的なディテールでモダンなユーティリティ感を演出します。",
    "classic design shirt with clean lines and a structured form, ideal for a formal occasion. it provides a sleek and professional appearance": "すっきりとしたラインと構築感のあるクラシックデザインのシャツです。フォーマルシーンに最適で、スリークで洗練された印象を与えます。",
    "coat in a minimalist design, featuring a classic collar and button closure. this garment offers a relaxed fit with a long silhouette, perfect for urban styling": "ミニマルなデザインのコートで、クラシックな襟とボタン留めが特徴です。ロングシルエットのリラックスフィットで、アーバンなスタイリングに最適です。",
    "coat with a minimalist design, featuring a sleek black finish and button closure. the coat is suitable for providing a refined and formal appearance": "ミニマルなデザインのコートで、スリークなブラック仕上げとボタン留めが特徴です。洗練されたフォーマルな印象を与えます。",
    "coat with a relaxed fit, featuring a subtle gradient design and hooded style for modern appeal. it is ideal for layering and transitioning between seasons": "リラックスフィットのコートで、さりげないグラデーションデザインとフード付きでモダンな印象です。レイヤードスタイルや季節の変わり目にも最適です。",
    "contrasting textures create a rugged yet sophisticated look, combining a luxurious vibe with functional warmth. the asymmetrical hem and structured shoulders provide an edgy silhouette, crafted with an attention to detail for a modern style": "異素材のコントラストがラギッドかつ洗練された印象を演出し、ラグジュアリーな雰囲気と機能的な暖かさを両立しています。アシンメトリーな裾と構築感のある肩がエッジの効いたシルエットを作り出し、細部までこだわったモダンなスタイルに仕上げています。",
    "crossbody bag featuring a structured, trapezoidal design with polished leather material. the bag is accented with a silver-tone zipper and buckle details, providing a sophisticated and functional look": "構築感のある台形シルエットのクロスボディバッグで、艶やかなレザー素材を使用しています。シルバートーンのジップとバックルディテールが洗練された機能美を演出します。",
    "crossbody bag with a crinkled texture and metallic accents, ideal for a stylish look. its compact size and unique design make it a versatile accessory": "クリンクル加工とメタリックアクセントが特徴のクロスボディバッグです。コンパクトなサイズと個性的なデザインで、様々なスタイルに合わせやすいアクセサリーです。",
    "down jacket with a high-neck design and a button-up front, offering warmth and style for cold weather": "ハイネックデザインとフロントボタンを備えたダウンジャケットで、寒い季節も暖かくスタイリッシュに過ごせます。",
    "down jacket with a sleek design and detachable hood, providing warmth and style for chilly weather. the jacket features a high collar and a front zip closure": "スリークなデザインと取り外し可能なフードを備えたダウンジャケットで、寒い季節も暖かくスタイリッシュに過ごせます。ハイカラーとフロントジップ留めが特徴です。",
    "down jacket with a sleek design, featuring a full zip closure. the jacket provides both warmth and style for the colder months": "スリークなデザインのダウンジャケットで、フルジップ留めが特徴です。寒い季節も暖かくスタイリッシュに過ごせます。",
    "flats designed with a sleek, minimalist silhouette featuring a bow detail on the toe. the shoe offers a streamlined profile with a subtle texture": "スリークでミニマルなシルエットのフラットシューズで、つま先にリボンディテールを添えています。さりげない質感でスマートな見た目です。",
    "flats featuring a plush, furry exterior with a soft texture, providing comfort and warmth. the design includes a decorative button on the upper front of the shoe": "起毛素材でふんわりとした柔らかい質感のフラットシューズで、履き心地と暖かさを兼ね備えています。アッパー前部にデコラティブボタンをあしらっています。",
    "form-fitting and sleek, this lightweight piece provides a contemporary feel with ribbed texture. the integrated hood adds a versatile, urban touch to its minimalist design, making it suitable for layering or standalone wear": "体にフィットするスリークでライトウェイトなアイテムで、リブ素材がモダンな印象を与えます。一体型のフードがミニマルなデザインにアーバンな雰囲気を添え、レイヤードでも単品でも活躍します。",
    "high top sneakers with a sleek design and smooth finish. these shoes feature a prominent strap for a secure fit and clean silhouette": "スリークなデザインとなめらかな仕上げのハイトップスニーカーです。存在感のあるストラップでフィット感とすっきりとしたシルエットを両立しています。",
    "hoodie in a sleek, minimalist design with a focus on comfort and style. it features a zip-up front with a subtle logo on the sleeve for added detail": "着心地とスタイルを両立したスリークでミニマルなデザインのフーディーです。フロントジップと袖のさりげないロゴがディテールを添えています。",
    "hoodie with a minimalist design, featuring a front zip and a sleeve patch detail. the hoodie has a relaxed fit and elastic cuffs, making it suitable for casual wear": "ミニマルなデザインのフーディーで、フロントジップと袖のパッチディテールが特徴です。リラックスフィットとゴム仕立ての袖口でカジュアルな着こなしに最適です。",
    "jacket with a crinkled texture and an adjustable hood. features convenient front pockets and a zip closure, ideal for versatile weather conditions": "クリンクル加工と調節可能なフードを備えたジャケットです。使い勝手の良いフロントポケットとジップ留めで、様々な天候に対応します。",
    "knitwear piece characterized by its relaxed fit and versatile style, ideal for layering. its dark hue and subtle detailing add to its sophisticated charm": "リラックスフィットで様々なスタイルに合わせやすいニットアイテムで、レイヤードにも最適です。ダークな色味とさりげないディテールが洗練された魅力を添えています。",
    "knitwear polo shirt with long sleeves and a soft texture, offering a relaxed fit for everyday wear. the subtle color adds a touch of elegance to the overall look, making it versatile for various occasions": "柔らかな質感の長袖ニットポロシャツで、リラックスフィットが日常使いに最適です。控えめな色味が上品さを添え、様々なシーンで活躍します。",
    "leather jacket with button-up front and sleek design, featuring a structured collar and practical pockets for style and functionality": "フロントボタンとスリークなデザインのレザージャケットで、構築感のある襟と機能的なポケットを備えています。",
    "long sleeve black t-shirt with a simple, classic design, featuring cuffed sleeves and a crew neck. ideal for casual and versatile styling": "シンプルでクラシックなデザインの長袖ブラックTシャツで、カフ仕立ての袖とクルーネックが特徴です。カジュアルで様々なスタイリングに最適です。",
    "low top sneakers with a sleek design and decorative pattern on the leather upper. the rubber sole and contrasting textures make them both stylish and practical": "スリークなデザインとレザーアッパーのデコラティブパターンが特徴のローカットスニーカーです。ラバーソールと異素材のコントラストでスタイリッシュかつ実用的です。",
    "low top sneakers with a sleek design featuring contrasting laces and a rounded toe cap. the shoes offer a modern aesthetic with a clean finish": "コントラストのレースとラウンドトゥキャップが特徴のスリークなローカットスニーカーです。すっきりとした仕上げでモダンな印象です。",
    "low top sneakers with a sleek design, featuring suede panels and a contrasting rubber sole. ideal for casual wear, offering both style and comfort": "スエードパネルとコントラストのラバーソールが特徴のスリークなローカットスニーカーです。カジュアルな着こなしにスタイルと快適さを両立します。",
    "midi dress with a unique asymmetric hemline, featuring a wrap design with a metal ring detail. the dress offers a sophisticated look ideal for formal occasions": "個性的なアシンメトリーヘムのミディドレスで、メタルリングディテール付きのラップデザインが特徴です。フォーマルシーンに最適な洗練された印象です。",
    "mini dress featuring a structured silhouette with a cinched waist and button-down front. its clean lines and simple design offer a versatile look": "構築感のあるシルエットのミニドレスで、絞られたウエストとフロントボタンが特徴です。すっきりとしたラインとシンプルなデザインで様々なスタイルに合わせやすい仕上がりです。",
    "shirt with a classic blue and white striped pattern, featuring a button-up front and a brand patch on the sleeve. the garment provides a casual yet stylish look": "クラシックなブルー×ホワイトのストライプ柄のシャツで、フロントボタンと袖のブランドパッチが特徴です。カジュアルながらスタイリッシュな印象です。",
    "shirt with a light blue denim aesthetic and button-down front closure. the shirt features a relaxed fit, ideal for casual wear": "ライトブルーデニムの風合いとフロントボタンダウン仕様のシャツです。リラックスフィットでカジュアルな着こなしに最適です。",
    "shirt with a sleek and crisp design, featuring a clean collar and a classic look. ideal for formal or smart-casual settings": "スリークでクリスプなデザインのシャツで、すっきりとした襟とクラシックな印象が特徴です。フォーマルやスマートカジュアルなシーンに最適です。",
    "shirt with a sleek design featuring snap button closures and dual chest pockets. ideal for casual or semi-formal settings with its structured collar and dark tone": "スナップボタン留めと胸元の2つのポケットが特徴のスリークなデザインのシャツです。構築感のある襟とダークトーンでカジュアル・セミフォーマルどちらにも最適です。",
    "shirt with pink and white stripes and button-up front. features a classic collar and left chest pocket with branding": "ピンク×ホワイトのストライプ柄とフロントボタンのシャツです。クラシックな襟と左胸にブランドロゴ入りのポケットを備えています。",
    "shorts with a textured green fabric and a simple design are equipped with a drawstring and button closure. they are perfect for casual wear, providing both comfort and style": "テクスチャー加工のグリーンの生地とシンプルなデザインのショーツで、ドローストリングとボタン留めを備えています。カジュアルな着こなしに快適さとスタイルを両立します。",
    "sunglasses featuring a stylish round frame design, marked by elegant black glossy finish. the product showcases a modern aesthetic with subtle branding on the temples": "スタイリッシュなラウンドフレームのサングラスで、上品なブラックのグロッシー仕上げが特徴です。テンプルのさりげないブランディングでモダンな印象です。",
    "sweater with a classic silhouette featuring a small embroidered logo on the chest. designed with ribbed cuffs and hem for a refined look": "クラシックなシルエットのセーターで、胸元に小さめの刺繍ロゴを添えています。リブ仕立ての袖口と裾で洗練された印象です。",
    "sweatshirt with a minimalistic design featuring a logo patch on the left arm. its versatile style is suitable for casual wear": "ミニマルなデザインのスウェットシャツで、左腕にロゴパッチを添えています。カジュアルな着こなしに合わせやすいスタイルです。",
    "t-shirt in faded navy with large cursive logo on the front. the short-sleeve design offers a relaxed fit for casual comfort": "フェード加工のネイビーに大きめの筆記体ロゴをフロントにあしらったTシャツです。半袖のリラックスフィットでカジュアルな着心地です。",
    "t-shirt with a classic design featuring minimalistic front text. the shirt has a relaxed fit and is ideal for casual wear": "クラシックなデザインのTシャツで、フロントにミニマルなロゴ文字をあしらっています。リラックスフィットでカジュアルな着こなしに最適です。",
    "t-shirt with a simple, fitted design in a solid color. ideal for casual and semi-formal occasions": "シンプルなフィットデザインの無地Tシャツです。カジュアル・セミフォーマルどちらのシーンにも最適です。",
    "t-shirt with long sleeves and minimalist branding, perfect for casual outfits. the shirt has a relaxed fit with a small logo on the front": "長袖でミニマルなブランディングのTシャツで、カジュアルな装いに最適です。リラックスフィットでフロントに小さめのロゴを添えています。",
    "t-shirt featuring a bold star design across the chest, combined with a relaxed fit. ideal for casual wear, this shirt offers both comfort and style": "胸元に大胆なスター柄をあしらったTシャツで、リラックスフィットが特徴です。カジュアルな着こなしに快適さとスタイルを両立します。",
    "t-shirt featuring a distinctive printed logo across the chest. the garment offers a relaxed fit and long sleeves, perfect for a comfortable look": "胸元に個性的なロゴプリントをあしらったTシャツです。リラックスフィットの長袖で、快適な着心地です。",
    "t-shirt featuring a minimalist design with a small logo on the chest. its simple style is perfect for everyday wear, emphasizing comfort and branding": "ミニマルなデザインのTシャツで、胸元に小さめのロゴを添えています。シンプルなスタイルで日常使いに最適です。",
    "t-shirt featuring a relaxed fit and minimalistic design, with branding on the chest. the tee offers a casual look suitable for everyday wear": "リラックスフィットでミニマルなデザインのTシャツで、胸元にロゴをあしらっています。日常使いに最適なカジュアルな仕上がりです。",
    "t-shirt with a simple design featuring a small logo patch on the chest. ideal for casual wear with its relaxed fit and soft fabric": "シンプルなデザインのTシャツで、胸元に小さめのロゴパッチを添えています。リラックスフィットと柔らかな生地でカジュアルな着こなしに最適です。",
    "the fendi textured finish shirt is a shirt in a relaxed, boxy silhouette with short sleeves and a spread collar. it features a concealed front button placket and an all-over geometric textured weave in a mid-blue tone": "フェンディのテクスチャード フィニッシュ シャツは、リラックスしたボクシーシルエットの半袖シャツで、スプレッドカラーが特徴です。フロントは隠しボタン仕立てで、ミッドブルートーンの総柄ジオメトリック織りを施しています。",
    "the maison margiela tabi toe ankle boots are ankle-length chelsea-style boot. with high-gloss upper, elastic side panels, and distinctive split-toe seam. features a low stacked heel, stitched welt and smooth rounded toe for a minimalist polished look": "メゾン マルジェラのタビトゥ アンクルブーツは、足首丈のチェルシースタイルブーツです。グロッシーなアッパーとゴム仕立てのサイドパネル、特徴的な足袋の割れ目シームを備えています。低めのスタックヒール、ウェルトステッチ、なめらかなラウンドトゥでミニマルで洗練された仕上がりです。",
    "trenchcoat with a classic double-breasted design and belted waist. it features wide lapels and a comfortable fit, ideal for layering in various weather conditions": "クラシックなダブルブレストデザインとベルト付きウエストのトレンチコートです。幅広のラペルと快適な着心地で、様々な気候でのレイヤードに最適です。",
    "tshirt featuring a simple design. it displays a small emblem on the left chest and offers a relaxed fit": "シンプルなデザインのTシャツです。左胸に小さめのエンブレムをあしらい、リラックスフィットです。",
    "wide, flowing silhouette creates a relaxed, utilitarian style. the large cargo pockets add a functional yet fashionable element. the smooth, slightly shiny texture enhances the modern, sleek aesthetic": "ワイドでフローイングなシルエットがリラックスしたユーティリティスタイルを演出。大きめのカーゴポケットが機能的かつファッショナブルな要素を添え、なめらかでわずかに光沢のある質感がモダンでスリークな印象を高めています。",
    "wide-leg jeans featuring a light blue wash and ripped details on both legs. the denim fabric offers a casual, distressed look that adds character to the outfit": "ライトブルーウォッシュと両脚のダメージディテールが特徴のワイドレッグジーンズです。デニム素材がカジュアルでダメージ感のある雰囲気を演出し、コーディネートに個性を添えます。",
    "wide-leg pants featuring a sleek design with a high elastic waistband. the pants offer a flowing silhouette suitable for both casual and formal occasions": "スリークなデザインとハイウエストのゴム仕立てが特徴のワイドレッグパンツです。フローイングなシルエットでカジュアル・フォーマルどちらにも最適です。",
    "wide-leg pants in a sleek design featuring a clean front with subtle pleating. these trousers are tailored for a contemporary look that merges classic style with modern comfort": "スリークなデザインのワイドレッグパンツで、さりげないプリーツを施したすっきりとしたフロントが特徴です。クラシックなスタイルとモダンな快適さを融合したコンテンポラリーな仕上がりです。",
    "wide-leg pants with a cropped design, featuring large side pockets and a high waist. the beige color adds a neutral tone, making them versatile for various styles": "クロップド丈のワイドレッグパンツで、大きめのサイドポケットとハイウエストが特徴です。ベージュカラーがニュートラルな印象を添え、様々なスタイルに合わせやすい仕上がりです。",
    "zip-up hoodie featuring a front logo patch and adjustable drawstrings, providing a casual yet stylish look. the piece is made from a subtle, dark material emphasizing comfort and practicality": "フロントのロゴパッチと調節可能なドローストリングが特徴のジップアップフーディーです。控えめなダークカラーの素材で、快適さと実用性を兼ね備えたカジュアルながらスタイリッシュな仕上がりです。",
    "cotton double twisted shirt and wool barathea midi dress": "コットンダブルツイストシャツ&ウールバラシアミディドレス",
    "loafer featuring a sleek metallic finish, adding a modern twist to a classic design. the shoe’s surface is smooth with subtle gathered details around the toe area": "スリークなメタリック仕上げがクラシックなデザインにモダンなひねりを加えたローファーです。表面はなめらかで、つま先周りにさりげないギャザーディテールを施しています。",
})


# labelsfashion.com round 2: unique per-product AI-generated leading
# sentences (the paragraph before the first bullet). Unlike the reusable
# short bullet phrases above, these are one-off marketing copy per
# product, but _translate_english_bullet_line() already runs its exact-
# match lookup against the leading-sentence line too (it has no bullet
# marker, so it is just another line in the split description) — so
# they slot into the same dictionary rather than needing a separate
# overlay mechanism.
_ENGLISH_BULLET_TRANSLATIONS.update({
    "balenciaga hoodies &amp; zip-ups redefine contemporary streetwear with this oversized design. crafted from premium 100% cotton in washed black, this hoodie features the signature logo patch. perfect for elevated casual styling with luxury comfort": "バレンシアガのオーバーサイズフーディーです。上質な100%コットンをウォッシュドブラックで仕立て、シグネチャーのロゴパッチをあしらっています。上質な着心地でカジュアルスタイリングを格上げします。",
    "balenciaga mini dresses showcase refined elegance with this structured cotton shirt dress. featuring a cinched waist and clean lines, this piece offers sophisticated versatility. crafted from premium cotton, it delivers comfort with polished style": "バレンシアガの構築感のあるコットンシャツワンピースです。絞られたウエストとすっきりとしたラインで、洗練された着回しやすさを実現。上質なコットン素材が快適な着心地と洗練されたスタイルを両立します。",
    "balenciaga shirts redefine contemporary menswear with this minimal oversized design. crafted from premium 100% cotton, this shirt features the brand's signature attention to detail. perfect for the modern gentleman seeking effortless sophistication": "バレンシアガのミニマルなオーバーサイズシャツです。上質な100%コットン素材で、ブランドならではの細部までこだわったディテールが特徴です。",
    "balenciaga shirts redefine contemporary streetwear with this hooded oversized design. crafted from premium 100% cotton, this piece features modern appeal. the relaxed silhouette makes it perfect for effortless luxury styling": "バレンシアガのフード付きオーバーサイズシャツです。上質な100%コットン素材でモダンな魅力を演出。リラックスしたシルエットが上質なスタイリングに最適です。",
    "balenciaga shirts represent timeless elegance with this standard cotton shirt. featuring clean architectural lines and structured tailoring. crafted from premium 100% cotton for exceptional comfort and durability": "バレンシアガのスタンダードなコットンシャツです。すっきりとしたアーキテクチュラルなラインと構築感のある仕立てが特徴。上質な100%コットン素材で快適な着心地と耐久性を両立します。",
    "balenciaga shirts showcase timeless elegance with this cotton folded shirt. featuring pink and white stripes, this piece embodies the brand's refined aesthetic. crafted from premium cotton with polyester embroidery details": "バレンシアガのコットンフォールデッドシャツです。ピンク×ホワイトのストライプ柄がブランドならではの洗練された美意識を体現。上質なコットン素材にポリエステルの刺繍ディテールを施しています。",
    "balenciaga shirts showcase timeless sophistication with this oversized navy and white striped design. crafted from premium cotton blend, this piece features the brand's signature aesthetic. perfect for elevated casual styling with contemporary appeal": "バレンシアガのオーバーサイズシャツです。ネイビー×ホワイトのストライプ柄がブランドならではの洗練された印象を演出。上質なコットンブレンド素材でカジュアルスタイリングを格上げします。",
    "balenciaga t-shirts redefine casual luxury with this medium fit design. crafted from premium cotton blend featuring subtle elastane for comfort. perfect for elevated everyday styling with the brand's signature minimalist aesthetic": "バレンシアガのミディアムフィットTシャツです。エラスタン混の上質なコットンブレンド素材で快適な着心地を実現。ブランドならではのミニマルな美意識が日常のスタイリングを格上げします。",
    "balenciaga t-shirts redefine luxury streetwear with this oversized cotton design. featuring a distinctive cursive logo in faded navy, this piece embodies effortless sophistication. crafted from premium 100% cotton for superior comfort and durability": "バレンシアガのオーバーサイズコットンTシャツです。フェード加工のネイビーに個性的な筆記体ロゴをあしらい、上質な100%コットン素材で快適な着心地と耐久性を実現しています。",
    "balenciaga t-shirts redefine luxury streetwear with this twisted design masterpiece. featuring bold star embroidery across the chest, this premium cotton tee elevates casual styling. crafted from superior materials, it delivers exceptional comfort and distinctive style": "バレンシアガのツイストデザインTシャツです。胸元に大胆なスター刺繍をあしらい、上質なコットン素材でカジュアルスタイリングを格上げします。",
    "balenciaga t-shirts represent the pinnacle of luxury streetwear crafted from premium materials. this medium fit design features minimalist aesthetics perfect for contemporary wardrobes. the dirty white colorway offers versatile styling options for modern fashion enthusiasts": "バレンシアガのミディアムフィットTシャツです。ミニマルな美意識が現代的なワードローブに最適。ダーティホワイトのカラーリングで様々なスタイリングに合わせやすい一枚です。",
    "balenciaga blazers redefine contemporary menswear with this sophisticated washed sb jacket. featuring a timeless houndstooth pattern, this piece combines classic tailoring with modern relaxed proportions. crafted to elevate both formal and semi-casual wardrobes with effortless luxury": "バレンシアガのウォッシュド加工SBジャケットです。タイムレスな千鳥格子柄でクラシックな仕立てとモダンなリラックスプロポーションを融合。フォーマル・セミカジュアルどちらのシーンにも上質さを添えます。",
    "balenciaga blazers redefine contemporary tailoring with this sophisticated washed sb jacket. crafted from fluid viscose gabardine, this piece embodies modern luxury. the relaxed fit design offers effortless elegance for the discerning gentleman": "バレンシアガのウォッシュド加工SBジャケットです。しなやかなビスコースギャバジン素材でモダンな上質さを体現。リラックスフィットで洗練された着こなしを実現します。",
    "balenciaga blazers represent the pinnacle of contemporary tailoring. crafted from premium 100% wool, this standard tailored jacket delivers sophisticated elegance. perfect for the modern gentleman seeking versatile luxury": "バレンシアガのスタンダードなテーラードジャケットです。上質な100%ウール素材で洗練されたエレガンスを表現しています。",
    "balenciaga blouses redefine contemporary elegance with this distinctive lace-up shirt. featuring an innovative side lace-up design, this piece transforms the classic button-up silhouette. crafted from a premium cotton-polyester blend for lasting comfort and structure": "バレンシアガの個性的なレースアップシャツです。サイドのレースアップデザインがクラシックなボタンアップシルエットに新鮮さを添えています。上質なコットン・ポリエステルブレンド素材で快適な着心地と形状安定性を実現しています。",
    "balenciaga bomber jackets redefine contemporary streetwear with this pleated tracksuit design. crafted from premium polyester, this piece features a relaxed fit perfect for modern wardrobes. the sophisticated construction combines athletic-inspired elements with luxury fashion sensibilities": "バレンシアガのプリーツトラックスーツデザインのボンバージャケットです。上質なポリエステル素材でリラックスフィットに仕立て、アスレチックなエレメントとラグジュアリーな感性を融合しています。",
    "balenciaga cargo pants combine luxury streetwear with modern utility design. featuring a relaxed silhouette crafted from technical polyamide blend fabric. perfect for contemporary wardrobes seeking elevated casual sophistication": "バレンシアガのカーゴパンツです。テクニカルなポリアミドブレンド素材でリラックスしたシルエットに仕立て、モダンなユーティリティ感を演出しています。",
    "balenciaga flats showcase sophisticated derby-style craftsmanship in premium black leather. these luxury shoes feature meticulous attention to detail. perfect for elevating both casual and formal ensembles": "バレンシアガのダービースタイルフラットシューズです。上質なブラックレザーで丁寧に仕立てられ、カジュアル・フォーマルどちらのスタイルも格上げします。",
    "balenciaga midi dresses redefine contemporary elegance with this distinctive lingerie-inspired design. featuring a relaxed cotton construction, this piece combines comfort with sophisticated styling. perfect for the modern woman seeking luxury versatility": "バレンシアガのミディドレスです。ランジェリーにインスパイアされた個性的なデザインで、リラックスしたコットン素材が快適な着心地と洗練されたスタイリングを両立します。",
    "balenciaga sweatshirts redefine contemporary streetwear with this distinctive long-sleeve design. featuring a bold orange and white logo print across the chest, this piece combines luxury craftsmanship with urban edge. perfect for the modern wardrobe seeking elevated casual style": "バレンシアガの長袖スウェットシャツです。胸元に大胆なオレンジ×ホワイトのロゴプリントをあしらい、ラグジュアリーな仕立てとアーバンな雰囲気を融合しています。",
    "balenciaga track pants redefine luxury streetwear with contemporary comfort. crafted from premium 100% cotton fleece featuring the signature bb garderobe embroidery. these relaxed-fit sweatpants offer effortless sophistication for modern wardrobes": "バレンシアガのトラックパンツです。上質な100%コットンフリース素材にシグネチャーのBB Garderobe刺繍をあしらい、リラックスフィットで洗練された着心地を実現しています。",
    "balenciaga trenchcoats redefine classic outerwear with this draped neck midi design. crafted from premium 100% cotton, this piece combines timeless elegance with contemporary sophistication. the relaxed fit ensures comfortable layering throughout the seasons": "バレンシアガのミディ丈トレンチコートです。ドレープネックのデザインが特徴で、上質な100%コットン素材がタイムレスなエレガンスとモダンな洗練さを融合。リラックスフィットで季節を問わずレイヤードしやすい仕上がりです。",
    "balenciaga wide-leg jeans redefine contemporary denim with effortless luxury. crafted from premium cotton, these statement pieces feature distressed details. perfect for the modern wardrobe seeking elevated casual wear": "バレンシアガのワイドレッグジーンズです。上質なコットン素材にダメージディテールを施し、存在感のある一枚に仕上げています。",
    "blouse with a sleeveless design and smooth fabric texture. its minimalistic style offers a versatile look suitable for various occasions": "ノースリーブでなめらかな質感のブラウスです。ミニマルなスタイルで様々なシーンに合わせやすい一枚です。",
    "denim shorts with a relaxed fit and embroidered patterns. the design features a light wash and raw hem for a casual look": "リラックスフィットの刺繍入りデニムショーツです。ライトウォッシュと切りっぱなしの裾がカジュアルな雰囲気を演出します。",
    "discover the epitome of minimalist luxury with jil sander t-shirts. crafted from premium 100% cotton, this essential piece embodies the brand's signature clean aesthetic. perfect for building a refined capsule wardrobe": "ジル サンダーのTシャツです。上質な100%コットン素材で、ブランドならではのクリーンな美意識を体現するベーシックアイテムです。",
    "discover the epitome of understated luxury with loewe t-shirts, featuring this regular fit design crafted from premium cotton blend. this essential piece showcases the brand's signature emblem on the chest. perfect for the discerning gentleman seeking effortless sophistication": "ロエベのレギュラーフィットTシャツです。上質なコットンブレンド素材に胸元のシグネチャーエンブレムをあしらったベーシックアイテムです。",
    "discover the refined elegance of jil sander blouses with this premium wool top. featuring a sophisticated pointed collar and minimalist design philosophy. crafted from luxurious 100% wool for exceptional comfort and timeless appeal": "ジル サンダーの上質なウールブラウスです。洗練されたポインテッドカラーとミニマルなデザインが特徴で、上質な100%ウール素材が快適な着心地とタイムレスな魅力を実現しています。",
    "discover the refined simplicity of jil sander t-shirts, featuring premium 100% cotton construction. this essential piece embodies the brand's minimalist aesthetic with clean lines. crafted to perfection, it represents timeless luxury in everyday wear": "ジル サンダーのTシャツです。上質な100%コットン素材で、すっきりとしたラインがブランドならではのミニマルな美意識を体現しています。",
    "hoodie featuring a classic zip-up design with a hood and drawstrings. it has a relaxed fit, making it suitable for casual wear": "クラシックなジップアップデザインのフーディーで、フードとドローストリングを備えています。リラックスフィットでカジュアルな着こなしに最適です。",
    "jil sander blouses showcase refined minimalism with this fluid viscose shirt. crafted from premium cotton, this piece features a glossy pastel pink finish. perfect for elevated everyday dressing with sophisticated appeal": "ジル サンダーのしなやかなビスコースシャツです。上質なコットン素材にグロッシーなパステルピンク仕上げを施し、洗練された日常のスタイリングを格上げします。",
    "jil sander flats showcase impeccable craftsmanship in these smooth leather moccasins. featuring a sleek metallic finish, these elegant slip-on shoes elevate any contemporary wardrobe. designed to blend classic sophistication with modern minimalism": "ジル サンダーのなめらかなレザーモカシンです。スリークなメタリック仕上げのエレガントなスリッポンシューズで、クラシックな上質さとモダンなミニマリズムを融合しています。",
    "loewe flats showcase timeless elegance with the pebble soft mule design. crafted from premium leather, these sophisticated slip-ons feature a minimalist silhouette. perfect for the modern woman seeking effortless luxury in her footwear collection": "ロエベのPebble Soft Muleデザインのフラットシューズです。上質なレザー素材でミニマルなシルエットに仕立てた、洗練されたスリッポンです。",
    "loewe shirts reach new heights of casual elegance with the anagram short sleeve shirt. featuring a light blue denim aesthetic, this piece is crafted from premium cotton for a soft, breathable feel. designed to elevate everyday dressing, it blends heritage craftsmanship with modern ease": "ロエベのAnagram半袖シャツです。ライトブルーデニムの風合いで、上質なコットン素材が柔らかく通気性の良い着心地を実現。伝統的な仕立てとモダンな快適さを融合しています。",
    "loewe sunglasses bring a sculptural edge to everyday eyewear with this small butterfly screen style. crafted from premium acetate, the frame features a bold butterfly silhouette. designed to elevate any look, these sunglasses combine spanish craftsmanship with contemporary design": "ロエベのSmall Butterfly Screenサングラスです。上質なアセテート素材のフレームが大胆なバタフライシルエットを描き、スペインの職人技とコンテンポラリーなデザインを融合しています。",
    "loewe sweaters bring understated luxury to the modern wardrobe, featuring a classic crew neck silhouette crafted from pure wool. this piece showcases the brand's signature embroidered logo on the chest. designed to elevate everyday layering, it pairs refined tailoring with everyday comfort": "ロエベのクルーネックセーターです。ピュアウール素材にブランドのシグネチャーである刺繍ロゴを胸元にあしらい、洗練された仕立てと日常使いの快適さを両立しています。",
    "loewe t-shirts reach new sculptural heights with this asymmetric t-shirt. crafted from a cotton-polyamide blend, it reimagines the classic tee through an architectural lens. perfect for those seeking a refined edge to their everyday wardrobe": "ロエベのアシンメトリーTシャツです。コットン・ポリアミドブレンド素材で、クラシックなTシャツをアーキテクチュラルな視点で再解釈しています。",
    "loewe flats crafted from luxurious lamb shearling offer unparalleled comfort and sophistication. these pebble soft ballerina shearl flats feature a plush, furry exterior that provides warmth and texture. designed to elevate your everyday wardrobe with effortless elegance": "ロエベのPebble Soft Ballerina Shearlフラットシューズです。上質なラムムートン素材でふんわりとした柔らかい質感に仕立て、暖かさと快適さを実現しています。",
    "loewe flats showcase exceptional spanish craftsmanship in this campo loafer design. featuring premium leather construction and a distinctive square toe silhouette. perfect for the discerning gentleman seeking refined casual elegance": "ロエベのCampoローファーです。上質なレザー素材と個性的なスクエアトゥシルエットが、スペインの卓越した職人技を物語っています。",
    "loewe leather jackets represent the pinnacle of luxury craftsmanship and contemporary design. this workwear-inspired piece features premium lambskin construction with a structured silhouette. perfect for elevating casual looks with sophisticated edge": "ロエベのレザージャケットです。ワークウェアにインスパイアされたデザインで、上質なラムスキン素材が構築感のあるシルエットを描いています。",
    "loewe midi dresses showcase sophisticated elegance through innovative design. this draped cotton dress features a distinctive wrap silhouette with metal ring detailing. crafted from premium 100% cotton for luxurious comfort and refined style": "ロエベのミディドレスです。個性的なラップシルエットにメタルリングディテールを添え、上質な100%コットン素材が快適な着心地と洗練されたスタイルを実現しています。",
    "maison margiela boots showcase the house's iconic split-toe silhouette in this refined ankle boot design. crafted from premium leather with a high-gloss finish, these chelsea-style boots. feature the distinctive tabi toe that defines the brand's avant-garde aesthetic. perfect for the modern gentleman seeking statement footwear with architectural appeal": "メゾン マルジェラのアンクルブーツです。ブランドを象徴するTabiの割れたつま先シルエットが特徴で、上質なレザー素材にグロッシーな仕上げを施したチェルシースタイルのブーツです。",
    "maison margiela high top sneakers represent the perfect fusion of luxury craftsmanship and contemporary streetwear. featuring premium white calf leather construction throughout, these sneakers showcase the brand's signature attention to detail. designed to elevate casual looks with sophisticated minimalism and timeless appeal": "メゾン マルジェラのハイトップスニーカーです。上質なホワイトカーフレザー素材で、ブランドならではの細部までこだわったディテールが特徴です。",
    "maison margiela low top sneakers represent the perfect fusion of contemporary design and artisanal craftsmanship. crafted from premium calf leather, these sneakers feature distinctive suede panel details. designed to elevate casual wardrobes with understated luxury": "メゾン マルジェラのローカットスニーカーです。上質なカーフレザー素材に個性的なスエードパネルディテールをあしらっています。",
    "maison margiela t-shirts represent the perfect fusion of minimalist design and luxury craftsmanship. crafted from premium 100% cotton, this pack of three delivers exceptional quality and comfort. featuring the brand's signature attention to detail and refined aesthetic": "メゾン マルジェラのTシャツ3枚セットです。上質な100%コットン素材で、優れた品質と快適な着心地を実現しています。",
    "maison margiela blouses represent the pinnacle of contemporary elegance. this long-sleeved shirt is crafted from a luxurious silk-cotton blend. the design embodies the brand's signature deconstructed aesthetic": "メゾン マルジェラの長袖シャツです。上質なシルク・コットンブレンド素材で、ブランドならではの脱構築的な美意識を体現しています。",
    "maison margiela cardholders showcase the house's signature minimalist aesthetic. crafted from premium textured calf leather in sophisticated black. these essential accessories feature the brand's iconic white stitch detailing": "メゾン マルジェラのカードホルダーです。上質なテクスチャー加工のブラックカーフレザー素材に、ブランドを象徴するホワイトステッチディテールをあしらっています。",
    "maison margiela coats represent the pinnacle of minimalist sophistication. this sleek black coat features refined tailoring and understated elegance. crafted from premium fabric blends for exceptional comfort and durability": "メゾン マルジェラのブラックコートです。洗練された仕立てで、上質なブレンド素材が快適な着心地と耐久性を実現しています。",
    "maison margiela flats showcase the house's signature minimalist aesthetic. these ballet shoes feature refined construction crafted from premium cotton-blend materials. perfect for elevating everyday elegance with understated luxury": "メゾン マルジェラのバレエシューズです。上質なコットンブレンド素材で丁寧に仕立てられ、日常の装いに上品さを添えます。",
    "maison margiela shirts represent the pinnacle of avant-garde tailoring and innovative design. this long-sleeved shirt is crafted from 100% virgin wool, featuring the brand's signature attention to detail. perfect for the discerning gentleman who appreciates contemporary luxury": "メゾン マルジェラの長袖シャツです。100%バージンウール素材で、ブランドならではの細部までこだわったディテールが特徴です。",
    "maison margiela shirts represent the pinnacle of contemporary menswear craftsmanship. this long-sleeved shirt features impeccable tailoring and timeless design elements. perfect for the discerning gentleman who values understated luxury": "メゾン マルジェラの長袖シャツです。完璧な仕立てとタイムレスなデザインエレメントが特徴です。",
    "maison margiela straight jeans showcase the house's dedication to refined minimalism. crafted from premium 100% cotton denim, these jeans feature the brand's signature approach to classic menswear. the washed finish creates a lived-in aesthetic perfect for contemporary styling": "メゾン マルジェラのストレートジーンズです。上質な100%コットンデニム素材に、ウォッシュド加工でこなれた雰囲気を演出しています。",
    "maison margiela trenchcoats redefine contemporary outerwear with this layered cotton design. featuring notched lapels and concealed fastening for refined elegance. crafted from premium 100% cotton for lasting comfort and style": "メゾン マルジェラのトレンチコートです。ノッチドラペルと隠しボタン留めが洗練された印象を演出。上質な100%コットン素材で快適な着心地とスタイルを両立しています。",
    "maison margiela wide-leg jeans redefine contemporary denim with architectural precision. crafted from premium 100% cotton, these pants feature a classic five-pocket construction. designed to elevate casual sophistication with an oversized silhouette": "メゾン マルジェラのワイドレッグジーンズです。上質な100%コットン素材でクラシックな5ポケット仕様、オーバーサイズシルエットが洗練されたカジュアルさを演出します。",
    "rick owens low top sneakers redefine casual luxury with a sculptural, minimalist silhouette. crafted from smooth leather, the jumbolace design pairs a rounded toe cap with bold contrasting laces. featuring a chunky rubber sole, this pair delivers the brand's signature avant-garde edge to everyday footwear": "リック オウエンスのJumbolaceローカットスニーカーです。なめらかなレザー素材にラウンドトゥキャップとコントラストのレースを組み合わせ、厚めのラバーソールでブランドならではのアバンギャルドな個性を表現しています。",
    "rick owens wide-leg pants define the tailored geth silhouette with sculptural precision. crafted from a luxurious virgin wool and elastane blend, these trousers merge structure with ease. featuring a cupro lining, they deliver refined comfort against a bold architectural line": "リック オウエンスのTailored Gethワイドレッグパンツです。上質なバージンウール・エラスタンブレンド素材で構築感と快適さを両立。キュプラの裏地で洗練された着心地を実現しています。",
    "sandals featuring a unique split-toe design with an adjustable strap across the upper. crafted from suede material with a sleek black sole for contrast": "個性的なスプリットトゥデザインのサンダルで、アッパーに調節可能なストラップを備えています。スエード素材にブラックソールのコントラストが特徴です。",
    "shirt with a structured design and contrasting pocket detail. the garment features a pointed collar and full-length button closure, suitable for versatile styling": "構築感のあるデザインとコントラストのポケットディテールが特徴のシャツです。ポインテッドカラーとフルボタン留めで、様々なスタイリングに対応します。",
    "shorts in a streamlined design featuring an adjustable drawstring waist. the fabric offers a sleek appearance suitable for casual and relaxed settings": "調節可能なドローストリングウエストを備えたすっきりとしたデザインのショーツです。カジュアルでリラックスしたシーンに最適です。",
    "stone island cargo pants bring a contemporary edge to everyday utility wear. crafted from 100% cotton, these trousers are designed to deliver both comfort and durability. featuring a relaxed silhouette, they are perfect for layering into a versatile wardrobe rotation": "ストーンアイランドのカーゴパンツです。100%コットン素材で快適な着心地と耐久性を両立。リラックスしたシルエットで様々なコーディネートに取り入れやすい一枚です。",
    "stone island down jacket combines technical outerwear expertise with sleek italian design. crafted from premium duck down padding, this jacket delivers exceptional warmth for the coldest months. featuring a clean silhouette and the brand's iconic logo badge, it embodies understated luxury streetwear": "ストーンアイランドのダウンジャケットです。上質なダックダウンで真冬も暖かく、すっきりとしたシルエットとブランドを象徴するロゴバッジが特徴です。",
    "stone island jackets represent the pinnacle of technical outerwear, and this short parka is no exception. featuring a distinctive crinkled texture, it delivers the brand's signature blend of function and refined style. crafted from 100% polyamide with a full polyester lining, it is designed to handle unpredictable conditions with ease": "ストーンアイランドのショートパーカーです。個性的なクリンクル加工が特徴で、100%ポリアミド素材にポリエステルの裏地を施し、様々な天候に対応します。",
    "stone island shorts combine premium craftsmanship with contemporary casual style. featuring textured green cotton fabric, these shorts deliver exceptional comfort. perfect for elevated everyday wear and weekend adventures": "ストーンアイランドのショーツです。テクスチャー加工のグリーンコットン素材で快適な着心地を実現しています。",
    "stone island t-shirts represent the brand's mastery of understated, functional design. this ss t-shirt is crafted from soft 100% cotton for everyday comfort. featuring a subtle chest logo patch, it delivers effortless style with a relaxed fit": "ストーンアイランドの半袖Tシャツです。柔らかな100%コットン素材で日常の着心地に配慮し、胸元にさりげないロゴパッチをあしらっています。",
    "stone island t-shirts represent the brand's signature blend of function and refined minimalism. this long-sleeve version is crafted from 100% cotton for a soft, breathable feel. featuring a small front logo and a relaxed fit, it embodies understated italian craftsmanship": "ストーンアイランドの長袖Tシャツです。100%コットン素材で柔らかく通気性の良い着心地。フロントの小さめのロゴとリラックスフィットが特徴です。",
    "stone island t-shirts represent the perfect fusion of italian craftsmanship and contemporary streetwear. this premium cotton tee features the brand's signature minimalist aesthetic. designed for the modern wardrobe with timeless appeal": "ストーンアイランドのTシャツです。上質なコットン素材で、ブランドならではのミニマルな美意識を体現しています。",
    "stone island hoodies are known for merging technical fabrics with clean, minimalist design, and this bomber hoodie is no exception. crafted from durable polyamide, it features a sleek zip-up front designed to elevate your everyday layering. perfect for cooler days, this piece brings understated stone island style to any wardrobe": "ストーンアイランドのボンバーフーディーです。耐久性のあるポリアミド素材にスリークなフロントジップを備え、寒い季節のレイヤードに最適です。",
    "stone island sweatshirts redefine contemporary casual wear with this premium ls polo design. crafted from 100% cotton, this piece combines comfort with the brand's signature technical aesthetic. perfect for modern wardrobes seeking elevated everyday essentials": "ストーンアイランドの長袖ポロシャツです。100%コットン素材で快適な着心地とブランドならではのテクニカルな美意識を両立しています。",
    "straight pants with elastic waistband and subtle drawstring detail. the design includes buttoned back pockets for added style and practicality": "ゴム仕立てのウエストバンドとさりげないドローストリングディテールが特徴のストレートパンツです。バックポケットはボタン留めで、実用性とスタイルを両立します。",
    "t-shirt with a sleek design and subtle embroidery on the chest. this piece offers a versatile look with a relaxed fit, perfect for everyday wear": "スリークなデザインで胸元にさりげない刺繍をあしらったTシャツです。リラックスフィットで日常使いに最適です。",
    "the bottega veneta t-shirt light cotton jersey represents effortless luxury in everyday wear. crafted from premium 100% cotton, this essential piece embodies the brand's commitment to exceptional quality. designed to elevate your casual wardrobe with understated italian elegance": "ボッテガ ヴェネタのライトコットンジャージーTシャツです。上質な100%コットン素材で、イタリアならではの洗練されたエレガンスをカジュアルなワードローブに添えます。",
    "the bottega veneta crossbody bags collection showcases the house's legendary intrecciato weaving technique. crafted from premium italian leather, this borsaavenue intr. 15 design epitomizes understated luxury. perfect for the discerning gentleman who values both style and functionality": "ボッテガ ヴェネタのクロスボディバッグです。ブランドを象徴するイントレチャート編みを施し、上質なイタリアンレザー素材でスタイルと機能性を両立しています。",
    "the disco gemini bag exemplifies rick owens crossbody bags at their most avant-garde. crafted from 100% ovine leather, it features a crinkled texture and sculptural metallic hardware. designed to elevate any minimalist ensemble, this piece merges function with directional design": "リック オウエンスのDisco Geminiバッグです。100%シープスキンレザー素材にクリンクル加工と彫刻的なメタル金具をあしらい、機能性と先鋭的なデザインを融合しています。",
    "the fendi shirts collection showcases sophisticated craftsmanship in this textured finish design. featuring a premium linen-cotton blend construction, this piece elevates casual elegance. designed to complement the modern gentleman's refined wardrobe": "フェンディのテクスチャード仕上げシャツです。上質なリネン・コットンブレンド素材で、カジュアルなエレガンスを格上げします。",
    "the jil sander midi dresses collection showcases this elegant pleated shirt dress. featuring a fully pleated design crafted from premium polyester. perfect for contemporary sophistication with effortless wearability": "ジル サンダーのエレガントなプリーツシャツドレスです。上質なポリエステル素材で総プリーツ仕様に仕立て、着心地の良さとモダンな洗練さを両立しています。",
    "the jil sander trenchcoats collection embodies minimalist elegance with contemporary functionality. crafted from premium 100% cotton, this hooded design represents the brand's signature clean aesthetic. perfect for modern wardrobes seeking timeless sophistication": "ジル サンダーのフード付きトレンチコートです。上質な100%コットン素材で、ブランドならではのクリーンな美意識を体現しています。",
    "the jil sander wide-leg pants showcase sophisticated minimalism in luxurious satin. crafted from a premium acetate-viscose blend, these trousers feature a relaxed fit. perfect for the modern woman seeking effortless elegance": "ジル サンダーのサテン素材のワイドレッグパンツです。上質なアセテート・ビスコースブレンド素材でリラックスフィットに仕立てています。",
    "the loewe crossbody bags collection showcases exceptional craftsmanship in this hammock flip design. featuring a distinctive trapezoidal silhouette crafted from premium vacuno-calf skin. this sophisticated piece combines functional elegance with contemporary luxury": "ロエベのHammock Flipクロスボディバッグです。上質なカーフスキン素材で個性的な台形シルエットに仕立て、機能的なエレガンスとモダンなラグジュアリー感を融合しています。",
    "the loewe hammock flip medium bag represents the pinnacle of spanish leather craftsmanship. crafted from premium 100% calf skin exterior, this iconic design transforms effortlessly from clutch to shoulder bag. perfect for the modern woman who values both style and versatility": "ロエベのHammock Flip Mediumバッグです。上質な100%カーフスキン素材で、クラッチからショルダーバッグへと自在に変化するアイコニックなデザインです。",
    "the loewe low top sneakers ballet runner 2.0 bring refined craftsmanship to everyday footwear. featuring a sleek silhouette and decorative leather pattern, this style captures loewe's signature blend of luxury and utility. crafted from premium leather, it's designed to elevate any casual or elevated outfit": "ロエベのBallet Runner 2.0ローカットスニーカーです。スリークなシルエットとレザーのデコラティブパターンで、ロエベならではのラグジュアリーとユーティリティ性を両立しています。",
    "the loewe wide-leg pants redefine contemporary elegance with their cropped silhouette. crafted from a luxurious cotton-silk blend, these beige trousers feature a sophisticated high-waisted design. perfect for the modern woman seeking effortless refinement in her wardrobe": "ロエベのワイドレッグパンツです。上質なコットン・シルクブレンド素材のベージュカラーで、クロップド丈のハイウエストデザインが洗練された印象です。",
    "the loewe sunglasses showcase sophisticated craftsmanship with their distinctive round frame silhouette. featuring premium acetate construction, these delta slim sunglasses deliver timeless elegance. perfect for discerning individuals who appreciate refined luxury accessories": "ロエベのDelta Slimサングラスです。個性的なラウンドフレームシルエットと上質なアセテート素材で、タイムレスなエレガンスを表現しています。",
    "the maison margiela folded collar cotton shirt represents contemporary luxury menswear at its finest. crafted from premium 100% cotton, this shirt features the brand's signature architectural approach to design. perfect for the modern gentleman seeking sophisticated yet relaxed elegance": "メゾン マルジェラのフォールデッドカラーコットンシャツです。上質な100%コットン素材で、ブランドならではのアーキテクチュラルなデザインアプローチが特徴です。",
    "the maison margiela long-sleeved shirt represents the pinnacle of contemporary menswear design. crafted from premium 100% cotton, this essential piece embodies the brand's minimalist aesthetic. perfect for the modern gentleman seeking understated luxury": "メゾン マルジェラの長袖シャツです。上質な100%コットン素材で、ブランドならではのミニマルな美意識を体現するベーシックアイテムです。",
    "the maison margiela midi dresses collection presents this innovative reversed shirtdress. featuring a unique hybrid construction of cotton double twisted shirt and wool barathea midi dress. crafted from premium materials, this piece embodies the brand's deconstructive design philosophy": "メゾン マルジェラの革新的なリバースシャツドレスです。コットンダブルツイストシャツとウールバラシアミディドレスを組み合わせた個性的なハイブリッド仕立てで、ブランドならではの脱構築的なデザイン哲学を体現しています。",
    "the rick owens bomber - dracuflight redefines the classic bomber silhouette. crafted from a polyamide-cotton blend, it delivers a sleek, architectural finish true to the designer's aesthetic. featuring a high stand-up collar and ribbed wool cuffs, this jacket brings sculptural edge to any wardrobe": "リック オウエンスのDracuflightボンバージャケットです。ポリアミド・コットンブレンド素材でスリークでアーキテクチュラルな仕上がり。ハイスタンドカラーとリブ仕立てのウール袖口が彫刻的な個性を添えています。",
    "the rick owens cappotto - buttoned brad coat brings sculptural minimalism to outerwear essentials. crafted from 100% new wool, this coat is designed to elevate any wardrobe. featuring a classic collar and clean button closure, it embodies the brand's signature avant-garde aesthetic": "リック オウエンスのButtoned Bradコートです。100%ニューウール素材で、クラシックな襟とすっきりとしたボタン留めがブランドならではのアバンギャルドな美意識を体現しています。",
    "the rick owens giacca - outershirt redefines the classic shirt-jacket hybrid. crafted from 100% new wool, this piece from rick owens delivers structured elegance with a dark, architectural silhouette. designed to bridge outerwear and shirting, it becomes a versatile layering staple for the modern wardrobe": "リック オウエンスのアウターシャツです。100%ニューウール素材で、ダークなアーキテクチュラルシルエットが構築感のあるエレガンスを実現。アウターとシャツの中間的な存在として、レイヤードの定番アイテムになります。",
    "the rick owens jackets collection showcases avant-garde design through this striking exploder piece. featuring premium shearling and textured leather construction, this jacket embodies the brand's signature aesthetic. designed to make a bold statement while providing exceptional warmth and comfort": "リック オウエンスのExploderジャケットです。上質なムートンとテクスチャー加工のレザー素材で、ブランドならではのアバンギャルドな美意識を体現。暖かさと快適さを兼ね備えた存在感のある一着です。",
    "the rick owens t-shirt - brad brings signature minimalism to an everyday essential. crafted from 100% cotton, this piece is designed to deliver a fitted, sculpted silhouette. featuring the label's distinctive attention to construction, it elevates a basic tee into a statement piece": "リック オウエンスのBrad Tシャツです。100%コットン素材でフィットした彫刻的なシルエットに仕立て、ベーシックなTシャツを個性的な一枚に格上げしています。",
    "the rick owens t-shirt - short crewneck ls delivers understated luxury in pure black cotton. featuring a crew neckline and cuffed long sleeves, this piece embodies the designer's signature minimalist aesthetic. crafted from 100% cotton, it offers a substantial handfeel that elevates everyday layering": "リック オウエンスのShort Crewneck LS Tシャツです。ピュアブラックの100%コットン素材で、クルーネックとカフ仕立ての長袖がミニマルな美意識を体現しています。",
    "the rick owens cargo pants showcase the designer's signature utilitarian aesthetic. crafted from premium 100% cotton, these pants feature a flowing wide-leg silhouette. perfect for the modern woman seeking elevated streetwear with functional design elements": "リック オウエンスのカーゴパンツです。上質な100%コットン素材でフローイングなワイドレッグシルエットに仕立て、機能的なデザインエレメントを取り入れています。",
    "the rick owens knit t-shirt cropped hooded rib ls tee represents contemporary minimalism at its finest. crafted from premium 100% cotton, this piece features the designer's signature architectural approach. perfect for the modern wardrobe seeking effortless sophistication": "リック オウエンスのクロップドフード付きリブニット長袖Tシャツです。上質な100%コットン素材で、ブランドならではのアーキテクチュラルなアプローチを体現しています。",
    "the stone island down bomber redefines cold-weather outerwear with technical precision. featuring a high-neck collar and quilted construction, this piece delivers insulation without bulk. crafted from premium materials, it embodies the brand's signature blend of function and style": "ストーンアイランドのダウンボンバージャケットです。ハイネックカラーとキルティング仕立てで、かさばらずに保温性を実現。ブランドならではの機能性とスタイルを両立しています。",
    "the stone island down jacket combines technical warmth with the brand's signature minimalist design. crafted from 100% polyamide, this piece is engineered to perform in cold conditions. featuring a detachable hood and high collar, it delivers both function and refined style": "ストーンアイランドのダウンジャケットです。100%ポリアミド素材で寒い季節にも対応。取り外し可能なフードとハイカラーで機能性と洗練されたスタイルを両立しています。",
    "the stone island hoodies collection welcomes this bomber hoodie, crafted from lightweight polyamide for everyday comfort. featuring the brand's signature sleeve patch detail, it blends utilitarian styling with understated luxury. designed to move seamlessly between casual and elevated looks, it's a versatile addition to any modern wardrobe": "ストーンアイランドのボンバーフーディーです。軽量なポリアミド素材で日常の快適さに配慮し、袖のシグネチャーパッチディテールがユーティリティ感と上質さを両立しています。",
    "the stone island sweatshirts collection defines understated luxury streetwear. this piece features a minimalistic silhouette crafted from a premium cotton-elastane blend. designed to elevate everyday layering, it embodies the brand's signature attention to detail": "ストーンアイランドのスウェットシャツです。上質なコットン・エラスタンブレンド素材でミニマルなシルエットに仕立て、ブランドならではの細部までこだわったディテールを取り入れています。",
    "these fendi straight jeans represent timeless italian craftsmanship in premium denim. featuring a classic straight-cut silhouette, these trousers offer effortless sophistication. crafted from 100% cotton, they deliver comfort and durability": "フェンディのストレートジーンズです。クラシックなストレートカットシルエットで、100%コットン素材が快適な着心地と耐久性を実現しています。",
    "this balenciaga knitwear piece showcases the house's mastery of contemporary luxury design. crafted from premium 100% cotton, this layered sweater dress features sophisticated detailing. perfect for modern wardrobes seeking versatile elegance": "バレンシアガのレイヤードセータードレスです。上質な100%コットン素材で洗練されたディテールを施しています。",
    "this balenciaga knitwear piece showcases the house's mastery of luxury essentials. crafted from premium 100% wool, this poloneck sweater offers refined comfort. the beige colorway epitomizes understated elegance": "バレンシアガのポロネックセーターです。上質な100%ウール素材で洗練された着心地を実現。ベージュカラーがさりげないエレガンスを演出します。",
    "this jil sander cardigan represents the pinnacle of luxury knitwear craftsmanship. featuring an exquisite blend of cashmere, wool, and silk, this piece embodies the brand's minimalist elegance. designed to elevate any wardrobe with understated sophistication": "ジル サンダーのカーディガンです。カシミヤ・ウール・シルクを贅沢にブレンドした素材で、ブランドならではのミニマルなエレガンスを体現しています。",
    "this jil sander knitwear piece exemplifies minimalist luxury at its finest. crafted from a premium 70% wool and 30% cashmere blend, this crew-neck sweater offers unparalleled comfort. the relaxed silhouette makes it perfect for contemporary wardrobes": "ジル サンダーのクルーネックセーターです。上質な70%ウール・30%カシミヤブレンド素材で、比類ない着心地を実現。リラックスしたシルエットが特徴です。",
    "this loewe midi dress represents the brand's signature approach to modern tailoring. part of the ss26 collection, this piece belongs to the coveted loewe midi dresses range. crafted from a cotton-elastane blend, it offers structure alongside everyday comfort": "ロエベのミディドレスです。SS26コレクションのアイテムで、コットン・エラスタンブレンド素材が構築感と日常の快適さを両立しています。",
    "white shirt with a crisp, formal design featuring a pointed collar. the garment sports a long-sleeve style with buttoned cuffs": "クリスプでフォーマルなデザインのホワイトシャツで、ポインテッドカラーが特徴です。長袖でカフはボタン留めです。",
})

# Five labelsfashion.com leading sentences use a " - " model-name separator
# (e.g. "The Rick Owens T-Shirt - Brad brings signature minimalism..."),
# which _clean_source_description()'s own `\s+-\s+` → newline+bullet
# substitution splits into two separate lines *before* the per-line
# translation lookup runs — so the single combined sentence in the
# dictionary above never matched. Adding both halves as their own entries
# fixes the 5 affected products (confirmed live: their descriptions still
# had raw English after the round-2 leading-sentence merge, all sharing
# this " - " pattern).
_ENGLISH_BULLET_TRANSLATIONS.update({
    "the rick owens t-shirt": "リック オウエンスのTシャツです。",
    "the rick owens giacca": "リック オウエンスのジャケットです。",
    "the rick owens bomber": "リック オウエンスのボンバージャケットです。",
    "the rick owens cappotto": "リック オウエンスのコートです。",
    "brad brings signature minimalism to an everyday essential. crafted from 100% cotton, this piece is designed to deliver a fitted, sculpted silhouette. featuring the label's distinctive attention to construction, it elevates a basic tee into a statement piece": "Bradは、フィットした彫刻的なシルエットに仕立てた100%コットン素材のモデル。ベーシックなTシャツを個性的な一枚に格上げしています。",
    "short crewneck ls delivers understated luxury in pure black cotton. featuring a crew neckline and cuffed long sleeves, this piece embodies the designer's signature minimalist aesthetic. crafted from 100% cotton, it offers a substantial handfeel that elevates everyday layering": "Short Crewneck LSは、ピュアブラックの100%コットン素材が上質なミニマリズムを体現。クルーネックとカフ仕立ての長袖でデザイナーならではのミニマルな美意識を表現し、しっかりとした肉厚な生地感が日常のレイヤードを格上げします。",
    "outershirt redefines the classic shirt-jacket hybrid. crafted from 100% new wool, this piece from rick owens delivers structured elegance with a dark, architectural silhouette. designed to bridge outerwear and shirting, it becomes a versatile layering staple for the modern wardrobe": "Outershirtは、クラシックなシャツとジャケットのハイブリッドを再解釈。100%ニューウール素材で、ダークなアーキテクチュラルシルエットが構築感のあるエレガンスを実現し、アウターとシャツの中間的な存在としてレイヤードの定番アイテムになります。",
    "dracuflight redefines the classic bomber silhouette. crafted from a polyamide-cotton blend, it delivers a sleek, architectural finish true to the designer's aesthetic. featuring a high stand-up collar and ribbed wool cuffs, this jacket brings sculptural edge to any wardrobe": "Dracuflightは、クラシックなボンバーシルエットを再解釈。ポリアミド・コットンブレンド素材でスリークかつアーキテクチュラルな仕上がりを実現し、ハイスタンドカラーとリブ仕立てのウール袖口が彫刻的な個性を添えています。",
    "buttoned brad coat brings sculptural minimalism to outerwear essentials. crafted from 100% new wool, this coat is designed to elevate any wardrobe. featuring a classic collar and clean button closure, it embodies the brand's signature avant-garde aesthetic": "Buttoned Brad Coatは、彫刻的なミニマリズムをアウターウェアに。100%ニューウール素材で、クラシックな襟とすっきりとしたボタン留めがブランドならではのアバンギャルドな美意識を体現しています。",
})


# labelsfashion.com round 2 (fresh re-collection, ~300-item batch): short
# reusable bullet phrases from products not covered by round 1's vocabulary.
_ENGLISH_BULLET_TRANSLATIONS.update({
    "1 zipped pocket at chest": "胸元にジップポケット1つ",
    "100% brass, palladium-plated": "真鍮100%、パラジウムコーティング",
    "100% calfskin leather": "カーフレザー100%",
    "100% leather sole: 100% rubber": "レザー100%、ソール:ラバー100%",
    "100% leather upper, 100% leather sole": "アッパー:レザー100%、ソール:レザー100%",
    "100% fabric upper, 100% leather": "アッパー:ファブリック100%、レザー100%",
    "100% fabric upper, 100% leather sole": "アッパー:ファブリック100%、ソール:レザー100%",
    "2 zipped slash pockets at front": "フロントにジップ式スラッシュポケット2つ",
    "4-stitch detailing": "Four Stitchesディテール",
    "above knee length": "膝上丈",
    "adjustable back strap": "調節可能なバックストラップ",
    "adjustable long straps": "調節可能なロングストラップ",
    "adjustable strap with logo": "ロゴ入り調節可能なストラップ",
    "adjustable waistband": "調節可能なウエストバンド",
    "ankle-height boot silhouette": "アンクル丈のブーツシルエット",
    "arm patch detail": "アームのパッチディテール",
    "asymmetric design": "アシンメトリーデザイン",
    "asymmetric wrap design": "アシンメトリーなラップデザイン",
    "asymmetrical single-button closure": "アシンメトリーなシングルボタン留め",
    "back pocket detail": "バックポケットディテール",
    "back yoke detail": "バックヨークディテール",
    "back yoke with pleating": "プリーツ入りバックヨーク",
    "belt loops around waistband": "ウエストバンド周りにベルトループ",
    "belt loops present": "ベルトループあり",
    "belt loops visible": "ベルトループが見える仕様",
    "black arm patch": "アームにブラックパッチ",
    "black fabric lining": "ブラックファブリックの裏地",
    "black material": "ブラック素材",
    "black sheer fabric": "ブラックのシアー素材",
    "black side hem label": "サイド裾にブラックのラベル",
    "black welt and rubber sole": "ブラックのウェルトとラバーソール",
    "blue denim fabric": "ブルーデニム素材",
    "boxy silhouette": "ボクシーシルエット",
    "branded heel detail": "ヒールにブランドディテール",
    "branded heel patch": "ヒールにブランドパッチ",
    "branded logo on tongue": "タンにブランドロゴ",
    "branding text on the foot": "足の甲にブランドテキスト",
    "brown color tone": "ブラウン系のカラートーン",
    "brown leather heel tab": "ブラウンレザーのヒールタブ",
    "brown leather lining": "ブラウンレザーの裏地",
    "brown suede material": "ブラウンスエード素材",
    "brown suede upper": "ブラウンスエードのアッパー",
    "button detailing on front": "フロントにボタンディテール",
    "button details": "ボタンディテール",
    "button-down closure": "ボタンダウン留め",
    "button-down front closure": "フロントボタンダウン留め",
    "button-up closure": "ボタンアップ留め",
    "buttoned neckline": "ボタン付きネックライン",
    "buttoned placket": "ボタン付き前立て",
    "calfskin; leather insole; leather outsole": "カーフスキン、レザーインソール、レザーアウトソール",
    "cargo side pocket": "サイドにカーゴポケット",
    "casual and versatile style": "カジュアルで着回しやすいスタイル",
    "chest branding": "胸元にブランドロゴ",
    "classic blue denim": "クラシックなブルーデニム",
    "classic fold-down collar": "クラシックなフォールドダウンカラー",
    "classic lace-up closure": "クラシックなレースアップ留め",
    "classic loafer silhouette": "クラシックなローファーシルエット",
    "classic pointed collar": "クラシックなポインテッドカラー",
    "clean finishing seams": "きれいな仕上げの縫い目",
    "closed heel construction": "クローズドヒール仕様",
    "collared design": "襟付きデザイン",
    "concealed button placket": "隠しボタン前立て",
    "concealed zipper closure at front": "フロントに隠しジップ留め",
    "contrasting rubber toe cap": "コントラストのラバートゥキャップ",
    "contrasting sole": "コントラストのソール",
    "corduroy fabric": "コーデュロイ素材",
    "corduroy material": "コーデュロイ素材",
    "crew length cut": "クルー丈カット",
    "crew neck ribbed collar": "リブ仕立てのクルーネック",
    "crew neck style": "クルーネックスタイル",
    "crinkled fabric": "クリンクル加工の素材",
    "crinkled fabric texture": "クリンクル加工の質感",
    "crinkled leather texture": "クリンクル加工のレザー質感",
    "croc-embossed glossy leather vamp": "クロコ型押しのグロッシーレザーヴァンプ",
    "curved handles": "カーブしたハンドル",
    "curved hemline with side slits": "サイドスリット入りのカーブした裾",
    "d-ring detail on front": "フロントにDリングディテール",
    "dark textured fabric": "ダークカラーのテクスチャー素材",
    "decorative welt stitching": "装飾的なウェルトステッチ",
    "deep indigo color": "ディープインディゴカラー",
    "delicate chain": "繊細なチェーン",
    "detachable shoulder strap": "取り外し可能なショルダーストラップ",
    "diagonal zipper closure": "斜めのジップ留め",
    "distressed texture": "ダメージ加工の質感",
    "drop shoulder seam": "ドロップショルダーの縫い目",
    "dropped shoulder seam design": "ドロップショルダーデザイン",
    "dual rivet detailing": "2つのリベットディテール",
    "dual top handles": "2本のトップハンドル",
    "dual zip closure": "ダブルジップ留め",
    "durable knit construction": "耐久性のあるニット仕立て",
    "elastic ankle cuffs": "ゴム仕立てのアンクルカフ",
    "elastic waistband with drawstring": "ドローストリング付きゴム仕立てウエスト",
    "embellished with rhinestones": "ラインストーンをあしらったデザイン",
    "embellishments on sides": "サイドに装飾",
    "embroidered brand logo": "ブランドロゴ刺繍",
    "embroidered branding on back": "バックにブランド刺繍",
    "embroidered eyelets": "刺繍入りアイレット",
    "embroidered knee details": "膝に刺繍ディテール",
    "embroidered logo patch": "刺繍ロゴパッチ",
    "embroidered patch logo": "刺繍パッチロゴ",
    "embroidered side design": "サイドに刺繍デザイン",
    "exterior (base): 100% lambskin, 100% calf skin": "表面(ベース):ラムスキン100%、カーフスキン100%",
    "exterior: 100% calf skin": "表面:カーフスキン100%",
    "fitted silhouette": "フィットしたシルエット",
    "flat sole design": "フラットソールデザイン",
    "fold-over cuff design": "折り返しカフデザイン",
    "folded cuff design": "折り返しカフデザイン",
    "front branded patch": "フロントにブランドパッチ",
    "front button adorned with discreet embellishment": "さりげない装飾を施したフロントボタン",
    "front drawstring": "フロントドローストリング",
    "front flap pocket": "フロントフラップポケット",
    "front flap with logo": "ロゴ入りフロントフラップ",
    "front kangaroo pockets": "フロントにカンガルーポケット",
    "front pouch pocket": "フロントにポーチポケット",
    "full-length front zipper": "フルレングスのフロントジップ",
    "full-length, straight silhouette": "フルレングスのストレートシルエット",
    "fur exterior texture": "ファーの表面質感",
    "furry exterior material": "ファー素材の表面",
    "glossy leather finish": "グロッシーなレザー仕上げ",
    "gold chain strap": "ゴールドチェーンストラップ",
    "gold detailing on temples": "テンプルにゴールドディテール",
    "gradient-tinted lenses": "グラデーションカラーのレンズ",
    "gum rubber sole": "ガムラバーソール",
    "hemline slightly tapered": "裾がわずかにテーパードした仕上げ",
    "hidden button placket front": "フロントに隠しボタン前立て",
    "high ankle coverage": "ハイアンクル丈",
    "high round neckline": "ハイラウンドネックライン",
    "high turtleneck design": "ハイタートルネックデザイン",
    "inner branded lining": "内側にブランドの裏地",
    "interior: 100% calf split, 100% lambskin": "内側:カーフスプリット100%、ラムスキン100%",
    "kangaroo pocket": "カンガルーポケット",
    "kangaroo pockets": "カンガルーポケット",
    "knee-high length": "ニーハイ丈",
    "knee-length cut": "膝丈カット",
    "knee-length style": "膝丈スタイル",
    "knot detailing": "ノットディテール",
    "knotted side details": "サイドにノットディテール",
    "knotted strap design": "ノットデザインのストラップ",
    "loewe embossed leather patch placed at the back": "バックにLOEWEのエンボスレザーパッチ",
    "loewe embossed tag placed at the side": "サイドにLOEWEのエンボスタグ",
    "lace-up closure with eyelets": "アイレット付きレースアップ留め",
    "large cargo pockets on sides": "サイドに大きめのカーゴポケット",
    "large chest pocket": "大きめの胸ポケット",
    "large draped collar": "大きめのドレープカラー",
    "large front pockets": "大きめのフロントポケット",
    "leather outsole with rubber island": "レザーアウトソール(ラバーアイランド付き)",
    "leather and suede upper": "レザー&スエードのアッパー",
    "leather construction": "レザー仕立て",
    "leather material": "レザー素材",
    "left sleeve logo patch": "左袖にロゴパッチ",
    "left sleeve patch": "左袖にパッチ",
    "light fabric texture": "軽やかな素材の質感",
    "lightweight fabric": "軽量素材",
    "lining: 100% calf leather": "裏地:カーフレザー100%",
    "lining: 100% calfskin leather": "裏地:カーフスキンレザー100%",
    "lining: polyethylene vinyl acetate (peva) 100%": "裏地:ポリエチレン酢酸ビニル(PEVA)100%",
    "lining: technical fabric": "裏地:テクニカルファブリック",
    "logo detail on heel": "ヒールにロゴディテール",
    "logo embossed on leather": "レザーにエンボスロゴ",
    "logo on left leg": "左裾にロゴ",
    "logo patch detail": "ロゴパッチディテール",
    "logo patch on arm": "アームにロゴパッチ",
    "logo patch on chest": "胸元にロゴパッチ",
    "logo patch on front": "フロントにロゴパッチ",
    "logo patch on leg": "裾にロゴパッチ",
    "logo patch on pocket": "ポケットにロゴパッチ",
    "long drawstrings": "長めのドローストリング",
    "long sleeves with button details": "ボタンディテール入りの長袖",
    "long sleeves with structured fit": "構築感のあるフィットの長袖",
    "long sleeves with wide cut": "ワイドカットの長袖",
    "low heel profile": "ローヒールのフォルム",
    "low profile design": "ローシルエットデザイン",
    "low stacked black heel": "ブラックのロースタックヒール",
    "main: shiny calfskin": "本体:グロッシーなカーフスキン",
    "mesh overlay pattern": "メッシュオーバーレイパターン",
    "metal eyelet accents": "メタルアイレットのアクセント",
    "metal front zipper": "フロントにメタルジップ",
    "metallic chain strap": "メタリックチェーンストラップ",
    "metallic eyelets": "メタリックアイレット",
    "metallic lock closures": "メタリックロック留め",
    "metallic pendant": "メタリックペンダント",
    "mid-length style": "ミディアム丈スタイル",
    "minimal seam detailing for sleek finish": "スリークな仕上がりのミニマルな縫い目ディテール",
    "minimalist aesthetic": "ミニマルな美意識",
    "mixed color design": "ミックスカラーデザイン",
    "moc toe with visible stitching": "ステッチが見えるモックトゥ",
    "multiple thigh straps": "複数のサイストラップ",
    "muted grey color": "落ち着いたグレーカラー",
    "muted olive tone": "落ち着いたオリーブトーン",
    "no visible pockets": "外側から見えるポケットなし",
    "notch lapel collar design": "ノッチドラペルカラーデザイン",
    "outer: 100% calf leather": "アウター:カーフレザー100%",
    "outer: sheepskin 100%": "アウター:シープスキン100%",
    "outsole: rubber": "アウトソール:ラバー",
    "padded ankle support": "パディング入りのアンクルサポート",
    "pair of side pockets": "サイドポケット2つ",
    "patch logo on sleeve": "袖にロゴパッチ",
    "patch on left sleeve": "左袖にパッチ",
    "penny strap design": "ペニーストラップデザイン",
    "penny-strap across the vamp": "ヴァンプにペニーストラップ",
    "pleated fabric detail": "プリーツ素材ディテール",
    "polished sheen finish": "磨き上げられた光沢仕上げ",
    "polo collar design": "ポロカラーデザイン",
    "printed text graphics": "テキストプリントグラフィック",
    "prominent front logo patch": "存在感のあるフロントロゴパッチ",
    "pull tab at back": "バックにプルタブ",
    "rectangular shape": "レクタングルシェイプ",
    "reflective silver elements": "リフレクティブなシルバーエレメント",
    "reinforced edges": "補強されたエッジ",
    "reinforced heel counter": "補強されたヒールカウンター",
    "reinforced sole": "補強されたソール",
    "reinforced toe and heel": "補強されたトゥとヒール",
    "relatively loose fit": "比較的ゆったりとしたフィット",
    "relaxed fit design": "リラックスフィットデザイン",
    "relaxed, oversized fit": "リラックスしたオーバーサイズフィット",
    "relaxed, unstructured fit": "リラックスした構築感のないフィット",
    "removable sleeve badge": "取り外し可能な袖バッジ",
    "ribbed ankle cuffs": "リブ仕立てのアンクルカフ",
    "ribbed crew neckline": "リブ仕立てのクルーネックライン",
    "ribbed fabric texture": "リブ素材の質感",
    "ribbed knit design": "リブニットデザイン",
    "ribbed knit texture": "リブニットの質感",
    "ribbed texture": "リブ仕立ての質感",
    "ribbed texture on the upper": "アッパーにリブ仕立ての質感",
    "rich brown leather": "深みのあるブラウンレザー",
    "round neck design": "ラウンドネックデザイン",
    "round toe shape": "ラウンドトゥシェイプ",
    "rounded hemline": "ラウンドした裾",
    "scoop neckline": "スクープネックライン",
    "seam detail on sides": "サイドに縫い目ディテール",
    "shell: 100% calfskin": "シェル:カーフスキン100%",
    "shell: 100% lambskin": "シェル:ラムスキン100%",
    "shiny black leather upper": "グロッシーなブラックレザーのアッパー",
    "shiny brown material": "グロッシーなブラウン素材",
    "shiny fabric surface": "グロッシーな素材の表面",
    "shiny gold finish": "グロッシーなゴールド仕上げ",
    "short sleeves baby doll dress/black": "半袖ベビードールワンピース/ブラック",
    "short length design": "ショート丈デザイン",
    "short sleeve construction": "半袖仕立て",
    "short sleeves extending to elbows": "肘まである半袖",
    "side flap pocket": "サイドフラップポケット",
    "side flap pockets": "サイドフラップポケット",
    "side logo patch": "サイドにロゴパッチ",
    "side piping detail": "サイドにパイピングディテール",
    "side pocket design": "サイドポケットデザイン",
    "side script reads 'standard'": "サイドに'Standard'のロゴ",
    "side slit details": "サイドにスリットディテール",
    "side slits at the hem": "裾にサイドスリット",
    "side snap pocket": "サイドにスナップポケット",
    "side vent placement for ease of movement": "動きやすさに配慮したサイドベント",
    "side zipper closure": "サイドジップ留め",
    "side-seam belt loops": "サイドシームにベルトループ",
    "signature arm logo patch": "シグネチャーのアームロゴパッチ",
    "silver-tone hardware": "シルバートーンの金具",
    "simple logo on chest": "胸元にシンプルなロゴ",
    "single-button cuffs": "シングルボタンのカフ",
    "sl short jumpsuit": "SLショートジャンプスーツ",
    "sleek metallic finish": "スリークなメタリック仕上げ",
    "sleek, modern design": "スリークでモダンなデザイン",
    "sleeve logo patch": "袖にロゴパッチ",
    "sleeveless design": "ノースリーブデザイン",
    "slightly extended lapel design": "わずかに長めのラペルデザイン",
    "slightly longer back length": "バック丈がわずかに長め",
    "slightly oversized silhouette": "わずかにオーバーサイズのシルエット",
    "slightly padded look": "わずかにパディングを施した印象",
    "slim fit design": "スリムフィットデザイン",
    "slim fit silhouette": "スリムフィットシルエット",
    "slim stiletto heel": "スリムなスティレットヒール",
    "slits at back for movement": "動きやすさに配慮したバックスリット",
    "small chest logo": "胸元に小さめのロゴ",
    "small circular chest logo": "胸元に小さめの円形ロゴ",
    "smooth black leather": "なめらかなブラックレザー",
    "smooth black leather heel counter": "なめらかなブラックレザーのヒールカウンター",
    "smooth knit footbed": "なめらかなニットのフットベッド",
    "smooth leather upper": "なめらかなレザーのアッパー",
    "smooth, lightweight cotton fabric": "なめらかで軽量なコットン素材",
    "smooth, matte fabric texture": "なめらかなマット素材の質感",
    "smooth, satin-like fabric texture": "なめらかなサテンライクな質感",
    "smooth, shiny fabric texture": "なめらかで光沢のある質感",
    "soft and comfortable texture": "柔らかく快適な質感",
    "soft and warm material": "柔らかく暖かい素材",
    "soft fabric texture": "柔らかな素材の質感",
    "soft flexible sole": "柔らかくしなやかなソール",
    "sole: leather with rubber insert": "ソール:レザー(ラバーインサート付き)",
    "solid color fabric": "無地の素材",
    "solid navy blue color": "無地のネイビーブルー",
    "solid slate blue color": "無地のスレートブルー",
    "split-toe front seam": "スプリットトゥのフロント縫い目",
    "square toe shape": "スクエアトゥシェイプ",
    "square woven back neck patch": "バックネックにスクエアの織りパッチ",
    "stacked block heel": "スタックブロックヒール",
    "stacked leather sole": "スタックレザーソール",
    "stitch detailing": "ステッチディテール",
    "stitched edges": "ステッチ入りのエッジ",
    "straight bottom hem": "ストレートな裾",
    "straight hemline at the front": "フロントにストレートな裾",
    "straight leg cut": "ストレートレッグカット",
    "straight leg silhouette": "ストレートレッグシルエット",
    "straight, loose hemline": "ストレートでゆったりとした裾",
    "streamlined, fitted waist structure": "すっきりとしたフィット感のあるウエスト仕立て",
    "stretchy material": "ストレッチ素材",
    "subtle branding on clasp": "留め具にさりげないブランドロゴ",
    "subtle chest logo": "胸元にさりげないロゴ",
    "subtle ribbed pattern": "さりげないリブ柄",
    "synthetic faux fur": "合成のフェイクファー",
    "tan leather interior lining": "タンレザーの内側裏地",
    "tan rubber sole": "タンカラーのラバーソール",
    "textured fabric": "テクスチャー素材",
    "textured fabric finish": "テクスチャー素材の仕上げ",
    "textured finish": "テクスチャー仕上げ",
    "textured grid pattern material": "グリッド柄のテクスチャー素材",
    "textured gum sole": "テクスチャー加工のガムソール",
    "textured knit pattern": "テクスチャーニット柄",
    "textured leather material": "テクスチャーレザー素材",
    "textured outsole": "テクスチャーアウトソール",
    "textured outsole pattern": "テクスチャー柄のアウトソール",
    "textured rubber sole": "テクスチャーラバーソール",
    "textured side pattern": "サイドにテクスチャー柄",
    "thick knit texture": "厚手のニット質感",
    "topstitched seam details throughout": "全体にトップステッチの縫い目ディテール",
    "tortoiseshell pattern": "べっ甲柄",
    "traditional point collar": "トラディショナルなポインテッドカラー",
    "turtleneck style": "タートルネックスタイル",
    "two-button placket": "2ボタンの前立て",
    "two-tone color scheme": "ツートンカラー",
    "uniform grey color": "均一なグレーカラー",
    "upper: 100% calfskin leather": "アッパー:カーフスキンレザー100%",
    "upper: 100% calfskin, sole: 100% rubber": "アッパー:カーフスキン100%、ソール:ラバー100%",
    "upper: 72% nylon, 28% elastane; sole: 100% rubber": "アッパー:ナイロン72%、エラスタン28%、ソール:ラバー100%",
    "vertical pinstripe pattern": "縦のピンストライプ柄",
    "vertical stripe pattern": "縦ストライプ柄",
    "visible brand logo": "見えるブランドロゴ",
    "visible front seam detailing": "フロントに見える縫い目ディテール",
    "visible front zippers": "見えるフロントジップ",
    "visible rivets": "見えるリベット",
    "visible sleeve patch": "見える袖パッチ",
    "visible stitching along edges": "エッジに沿った見えるステッチ",
    "waffle-pattern sole": "ワッフル柄のソール",
    "waist tie belt for adjustable fit": "調節可能なウエストタイベルト",
    "white rubber sole": "ホワイトラバーソール",
    "white script design": "ホワイトの筆記体デザイン",
    "wide leg design": "ワイドレッグデザイン",
    "wool 78%, polyamide 22%": "ウール78%、ポリアミド22%",
    "woven sleeveless jumpsuit": "織りのノースリーブジャンプスーツ",
    "woven pattern texture": "織り柄の質感",
    "woven vamp design": "織りのヴァンプデザイン",
    "yellow and blue accents": "イエロー&ブルーのアクセント",
    "zigzag sole pattern": "ジグザグ柄のソール",
    "zip closure on front": "フロントにジップ留め",
    "zippered interior pocket": "内側にジップポケット",
    "zippered main compartment": "ジップ式メインコンパートメント",
    "zippered pocket on sleeve": "袖にジップポケット",
    "adjustable ankle strap": "調節可能なアンクルストラップ",
    "attached sock with worn-out effect": "使用感を演出したソックス一体型",
    "double b logo inlaid patch at chest": "胸元にダブルBロゴのインレイパッチ",
    "double-ended zip fastening": "両開きジップ留め",
    "flexible leather outsole": "しなやかなレザーアウトソール",
    "metal bb logo on the back of the heel": "ヒールバックにメタルBBロゴ",
    "mid waist, loose leg": "ミドルウエスト、ルーズレッグ",
    "rubber-injected leather outsole": "ラバー注入のレザーアウトソール",
    "slash pockets, rear welt pocket": "スラッシュポケット、バックにウェルトポケット",
    "squared leather lace closure": "スクエアレザーレース留め",
    "squared leather laces": "スクエアレザーレース",
    "tone-on-tone covered heel": "トーンオントーンのカバードヒール",
    "worn-out, washed-out and dirty effect": "使用感・ウォッシュド・ダーティ加工",
})


# labelsfashion.com round 2 continued: longer full-sentence "bullet"
# lines from the same fresh re-collection batch.
_ENGLISH_BULLET_TRANSLATIONS.update({
    "beanie with a ribbed texture and a branded patch on the front. this piece offers both style and warmth, ideal for colder seasons": "リブ仕立ての質感とフロントにブランドパッチをあしらったビーニーです。スタイルと暖かさを両立し、寒い季節に最適です。",
    "beanie with ribbed knit texture and a prominent front logo patch. crafted for warmth and style, this headwear adds a chic touch to any outfit": "リブニットの質感とフロントに存在感のあるロゴパッチが特徴のビーニーです。暖かさとスタイルを兼ね備え、コーディネートにシックな印象を添えます。",
    "beanie with ribbed texture and a fold-over brim, featuring a logo patch on the front. this accessory complements casual outfits": "リブ仕立ての質感と折り返しブリムが特徴のビーニーで、フロントにロゴパッチをあしらっています。カジュアルなコーディネートに合わせやすいアイテムです。",
    "bilbao bucket medium 2030 smooth calf exterior: 100.0% vacuno-calf skin interior: 100.0% vacuno-calf split": "Bilbao Bucket Medium 2030 スムースカーフ 表面:カーフスキン100% 内側:カーフスプリット100%",
    "blouse featuring a crinkled texture and a loose fit. it has a button-down front and long sleeves, creating an elegant casual look": "クリンクル加工の質感とルーズフィットが特徴のブラウスです。ボタンダウンフロントと長袖で、エレガントカジュアルな印象を演出します。",
    "blouse featuring a mixed color design with printed graphics and a deep neckline. the garment combines light and dark panels for a striking look": "ミックスカラーデザインとプリントグラフィック、ディープネックラインが特徴のブラウスです。明暗のパネルを組み合わせ、印象的な仕上がりです。",
    "blouse in black with a sheer fabric and long sleeves, featuring a subtle ribbed pattern. the garment has a slim fit and a hood, adding a unique touch to its minimalist design": "ブラックのシアー素材と長袖が特徴のブラウスで、さりげないリブ柄をあしらっています。スリムフィットとフード付きで、ミニマルなデザインに個性を添えています。",
    "body: thermoplastic polyurethane, polyamide, polyurethane, polyester, elastane": "本体:熱可塑性ポリウレタン、ポリアミド、ポリウレタン、ポリエステル、エラスタン",
    "bomber jacket with a modern design, featuring a sleek corduroy finish. the garment includes a distinctive patch on the sleeve and a prominent pocket detail": "モダンなデザインのボンバージャケットで、スリークなコーデュロイ仕上げが特徴です。袖に個性的なパッチと存在感のあるポケットディテールを施しています。",
    "bomber jacket with a sleek and glossy finish, featuring a classic zip-up style. it has ribbed cuffs and hem, adding structure to its slightly oversized fit": "スリークでグロッシーな仕上げのボンバージャケットで、クラシックなジップアップスタイルが特徴です。リブ仕立ての袖口と裾が、わずかにオーバーサイズなフィットに構築感を添えています。",
    "bomber jacket with a sleek design featuring a straight hemline and metal front zipper. the jacket includes ribbed cuffs and a subtle logo on the left chest": "ストレートな裾とメタルのフロントジップが特徴のスリークなボンバージャケットです。リブ仕立ての袖口と左胸にさりげないロゴをあしらっています。",
    "bomber jacket with sleek, shiny finish and ribbed cuffs. the jacket features multiple pockets and a front zipper closure, offering both style and functionality": "スリークで光沢のある仕上げとリブ仕立ての袖口が特徴のボンバージャケットです。複数のポケットとフロントジップ留めで、スタイルと機能性を両立しています。",
    "boots featuring a sleek pointed toe and a slim heel design. the high ankle coverage and side zipper add a modern touch": "スリークなポインテッドトゥとスリムなヒールデザインが特徴のブーツです。ハイアンクル丈とサイドジップがモダンな印象を添えます。",
    "boots with a glossy leather upper and distinctive split-toe (tabi) detail. ankle-height design features elastic side panels, a pull tab and a stacked block heel for structured wear": "グロッシーなレザーアッパーと個性的なスプリットトゥ(Tabi)ディテールが特徴のブーツです。アンクル丈のデザインにゴム仕立てのサイドパネル、プルタブ、スタックブロックヒールを備え、構築感のある仕上がりです。",
    "boots with a sleek design and smooth finish, featuring elastic side panels and a pull tab for easy wear. the style is versatile, suitable for various occasions": "スリークなデザインとなめらかな仕上げが特徴のブーツで、ゴム仕立てのサイドパネルとプルタブで着脱しやすい仕様です。様々なシーンに合わせやすいスタイルです。",
    "boots with luxurious fur texture and sparkling embellishments, creating a stylish statement piece. ideal for making a bold fashion statement while ensuring warmth and comfort": "贅沢なファーの質感ときらめく装飾が特徴の存在感のあるブーツです。暖かさと快適さを兼ね備え、大胆なファッションステートメントを演出します。",
    "cap designed with a curved brim and front logo detailing, providing a simple yet stylish accessory. the cap features eyelets for ventilation and an adjustable back strap for a customizable fit": "カーブしたブリムとフロントロゴディテールが特徴のシンプルながらスタイリッシュなキャップです。通気性のあるアイレットと調節可能なバックストラップを備えています。",
    "cardholder with a woven pattern and minimalist design, providing a sleek look for organizing cards. compact and practical, it is ideal for everyday use": "織り柄とミニマルなデザインが特徴のカードホルダーで、スリークな印象でカードを整理できます。コンパクトで実用的、日常使いに最適です。",
    "cargo jeans showcasing a relaxed cut with detailed embroidery on the knees. the jeans offer a casual, stylish appearance suited for everyday wear": "リラックスしたカットと膝の刺繍ディテールが特徴のカーゴジーンズです。カジュアルでスタイリッシュな印象で、日常使いに最適です。",
    "cargo pants featuring a classic straight-leg silhouette in a versatile beige color. designed for both style and utility, these pants offer a relaxed yet structured fit": "クラシックなストレートレッグシルエットと合わせやすいベージュカラーが特徴のカーゴパンツです。スタイルと機能性を両立し、リラックスしながらも構築感のあるフィットです。",
    "cargo pants featuring a stylish and functional look, designed with practical details and a modern fit. they are perfect for a casual yet trendy appearance": "スタイリッシュで機能的な印象のカーゴパンツで、実用的なディテールとモダンなフィットが特徴です。カジュアルながらトレンド感のある仕上がりです。",
    "cargo pants with a sleek design and a relaxed fit, featuring multiple pockets for functionality. the pants are ideal for casual wear": "スリークなデザインとリラックスフィットが特徴のカーゴパンツで、複数のポケットで機能性を高めています。カジュアルな着こなしに最適です。",
    "cargo pants with an elongated drawstring and zip detail at the waist. the pants feature a relaxed fit and a straight leg design, suitable for casual outings": "長めのドローストリングとウエストのジップディテールが特徴のカーゴパンツです。リラックスフィットとストレートレッグデザインで、カジュアルな外出に最適です。",
    "cargo pants with wide legs and a relaxed fit, featuring a distinctive printed logo patch on the thigh. these pants are designed with an elastic waistband and drawstring for adjustable comfort": "ワイドレッグとリラックスフィットが特徴のカーゴパンツで、サイに個性的なプリントロゴパッチをあしらっています。ゴム仕立てのウエストとドローストリングで快適な着心地を実現しています。",
    "cargo pants featuring a casual design with multiple pockets, ideal for everyday wear. these pants offer a relaxed fit with an elastic waistband for comfort": "カジュアルなデザインと複数のポケットが特徴のカーゴパンツで、日常使いに最適です。リラックスフィットとゴム仕立てのウエストで快適な着心地です。",
    "cargo pants with a contemporary design featuring long drawstrings. these trousers offer a sleek look, focusing on style and comfort": "コンテンポラリーなデザインと長めのドローストリングが特徴のカーゴパンツです。スタイルと快適さを重視したスリークな仕上がりです。",
    "cargo pants with a relaxed fit, featuring subtle branding on the left leg. these pants are designed for comfort and easy movement": "リラックスフィットが特徴のカーゴパンツで、左裾にさりげないブランドロゴをあしらっています。快適さと動きやすさに配慮したデザインです。",
    "cargo pants with a tactical design featuring multiple strap details on the thighs. these pants offer functionality and style, suitable for a contemporary wardrobe": "タクティカルなデザインが特徴のカーゴパンツで、サイに複数のストラップディテールをあしらっています。機能性とスタイルを両立し、コンテンポラリーなワードローブに最適です。",
    "classic design with a polished finish, offering a sophisticated and timeless style. the lace-up closure and round toe silhouette enhance its formal appeal, suitable for various elegant occasions": "洗練された仕上げのクラシックなデザインで、上品でタイムレスなスタイルです。レースアップ留めとラウンドトゥシルエットがフォーマルな印象を高め、様々なエレガントなシーンに最適です。",
    "clutch with an elegant woven design and metallic chain strap, perfect for adding a touch of sophistication to any outfit": "エレガントな織りデザインとメタリックチェーンストラップが特徴のクラッチバッグで、コーディネートに上品さを添えます。",
    "clutches &amp; pouches crafted with premium suede leather, featuring a minimalist design and structured silhouette. the bag includes elongated straps for versatile carrying options": "上質なスエードレザー素材のクラッチ&ポーチです。ミニマルなデザインと構築感のあるシルエットが特徴で、長めのストラップで様々な持ち方に対応します。",
    "coat featuring an asymmetric design with an oversized fit and a large draped collar. the garment includes a prominent diagonal zipper closure, offering a modern and sleek look": "アシンメトリーなデザインとオーバーサイズフィット、大きめのドレープカラーが特徴のコートです。存在感のある斜めのジップ留めで、モダンでスリークな印象です。",
    "coat with a loose, comfortable fit, featuring large pockets and a high collar for added style. it is designed for both function and fashion, making it a versatile outerwear choice": "ゆったりと快適なフィットのコートで、大きめのポケットとハイカラーが特徴です。機能性とファッション性を兼ね備えた、着回しやすいアウターです。",
    "crisp and tailored look with a classic aesthetic, offering a structured and professional style. the sharp collar and clean lines exude simplicity, while the slightly oversized fit provides a modern touch": "クラシックな美意識のクリスプでテーラードな印象で、構築感のあるプロフェッショナルなスタイルです。シャープな襟とすっきりとしたラインがシンプルさを表現し、わずかにオーバーサイズなフィットがモダンな印象を添えます。",
    "crossbody bag in sleek black leather, designed for both style and utility. it features a bold logo on the adjustable strap and a spacious zippered compartment for essentials": "スリークなブラックレザー素材のクロスボディバッグで、スタイルと実用性を両立しています。調節可能なストラップに大胆なロゴをあしらい、ジップ式の広々としたコンパートメントを備えています。",
    "culottes with a modern asymmetric design and structured style. the garment features a unique wrap detail and raw hem finish for a contemporary look": "モダンなアシンメトリーデザインと構築感のあるスタイルが特徴のキュロットです。個性的なラップディテールと切りっぱなしの裾で、コンテンポラリーな印象です。",
    "draped sweater 8996 wool exterior: 0.99% poliamida-polyamide 1.0% poliester-polyester 98.01% lana-wool": "Draped Sweater 8996 ウール 表面:ポリアミド0.99%、ポリエステル1.0%、ウール98.01%",
    "drawstring long redefines the cargo pant silhouette. crafted from a premium cotton-elastane blend, this style delivers a sleek, contemporary edge. featuring signature long drawstrings, it captures the designer's distinct architectural approach to menswear": "Drawstring Longは、カーゴパンツのシルエットを再解釈。上質なコットン・エラスタンブレンド素材でスリークでコンテンポラリーな個性を表現し、シグネチャーの長めのドローストリングがデザイナーならではのアーキテクチュラルなメンズウェアへのアプローチを体現しています。",
    "drawstring cargo pants featuring a bold white script. these pants have a relaxed fit and visible side piping": "大胆なホワイトの筆記体ロゴが特徴のドローストリングカーゴパンツです。リラックスフィットで、サイドパイピングが見える仕様です。",
    "elegant, tailored silhouette with an asymmetrical front closure. the sleek design exudes sophistication and modernity, suitable for professional and formal occasions": "エレガントでテーラードなシルエットにアシンメトリーなフロント留めを施しています。スリークなデザインが上品さとモダンさを演出し、ビジネス・フォーマルなシーンに最適です。",
    "flats crafted from textured leather with a minimalist design. these shoes feature a lace-up front and a soft, flexible sole for comfort and style": "テクスチャーレザー素材のミニマルなデザインのフラットシューズです。フロントレースアップと柔らかくしなやかなソールで、快適さとスタイルを両立しています。",
    "flats with a unique knotted strap design, offering a modern and stylish look. perfect for casual wear with a distinctive logo on the insole for added branding": "個性的なノットストラップデザインが特徴のフラットシューズで、モダンでスタイリッシュな印象です。インソールに個性的なロゴをあしらい、カジュアルな着こなしに最適です。",
    "high top sneakers with a modern two-tone design, featuring padded ankle support and chunky laces for enhanced style and comfort": "モダンなツートンデザインが特徴のハイトップスニーカーで、パディング入りのアンクルサポートと太めのレースでスタイルと快適さを高めています。",
    "hoodie with a casual design featuring a kangaroo pocket and adjustable drawstrings. the garment includes a distinctive patch on the left sleeve": "カジュアルなデザインのフーディーで、カンガルーポケットと調節可能なドローストリングが特徴です。左袖に個性的なパッチをあしらっています。",
    "hoodie with a classic fit featuring a front kangaroo pocket and adjustable drawstring hood. it's designed for casual comfort and everyday wear": "クラシックなフィットのフーディーで、フロントにカンガルーポケット、調節可能なドローストリング付きフードが特徴です。カジュアルな快適さで日常使いに最適です。",
    "hoodie with a modern design and arm patch detailing. it features an adjustable drawstring hood and a front pouch pocket for added functionality": "モダンなデザインとアームパッチディテールが特徴のフーディーです。調節可能なドローストリング付きフードとフロントポーチポケットで機能性を高めています。",
    "hoodie with relaxed fit and kangaroo pocket, perfect for casual wear. the soft, light blue fabric provides comfort and style": "リラックスフィットとカンガルーポケットが特徴のフーディーで、カジュアルな着こなしに最適です。柔らかなライトブルーの素材が快適さとスタイルを両立します。",
    "jacket featuring a rich corduroy texture with a distinct left chest pocket. the garment has buttoned cuffs and a classic collar design": "深みのあるコーデュロイの質感が特徴のジャケットで、左胸に個性的なポケットをあしらっています。ボタン留めの袖口とクラシックな襟デザインです。",
    "knitwear in a muted olive tone featuring a relaxed fit with ribbed cuffs and hem. the garment has a distinctive logo patch on the left sleeve, adding a subtle branding detail": "落ち着いたオリーブトーンのニットウェアで、リラックスフィットとリブ仕立ての袖口・裾が特徴です。左袖に個性的なロゴパッチをあしらい、さりげないブランディングを添えています。",
    "knitwear with a high collar and button-down front, offering warmth and style. the design features ribbed cuffs and a patch on the sleeve for a distinctive look": "ハイカラーとボタンダウンフロントが特徴のニットウェアで、暖かさとスタイルを両立しています。リブ仕立ての袖口と袖のパッチが個性的な印象です。",
    "leather jacket with a minimalist design, featuring a sleek appearance and functional front pockets. the jacket includes a prominent front zipper and a structured collar": "ミニマルなデザインのレザージャケットで、スリークな印象と機能的なフロントポケットが特徴です。存在感のあるフロントジップと構築感のある襟を備えています。",
    "leather shoes with a sleek design and textured finish, perfect for formal occasions. these shoes feature a low heel and classic lace-up closure for a timeless look": "スリークなデザインとテクスチャー仕上げが特徴のレザーシューズで、フォーマルなシーンに最適です。ローヒールとクラシックなレースアップ留めでタイムレスな印象です。",
    "level t represents modern minimalism at its finest. crafted from premium 100% cotton, this essential piece features the designer's signature aesthetic. perfect for the contemporary wardrobe seeking understated luxury": "Level Tは、モダンなミニマリズムを体現するベーシックアイテムです。上質な100%コットン素材で、デザイナーならではの美意識を表現しています。",
    "loose-fitting with a modern, minimalist design, this item emphasizes fluidity and comfort. the smooth finish and subtle sheen contribute to an elegant and polished appearance, suitable for versatile styling": "モダンでミニマルなデザインのルーズフィットアイテムで、流れるようなシルエットと快適さを強調しています。なめらかな仕上げとさりげない光沢がエレガントで洗練された印象を演出し、様々なスタイリングに合わせやすい一枚です。",
    "low top sneakers featuring a furry texture and embroidered details. these sneakers combine comfort with a stylish touch, making them an eye-catching choice": "ファーの質感と刺繍ディテールが特徴のローカットスニーカーです。快適さとスタイリッシュな印象を兼ね備え、目を引く一足です。",
    "low top sneakers featuring a unique mesh overlay design and distinct color accents. these sneakers combine style and comfort with a sporty aesthetic and durable sole": "個性的なメッシュオーバーレイデザインとカラーアクセントが特徴のローカットスニーカーです。スポーティーな美意識と耐久性のあるソールで、スタイルと快適さを両立しています。",
    "low top sneakers in a classic black and white design, seamlessly blending style with comfort. the shoes feature a textured sole and metal eyelets on the side panels": "クラシックなブラック&ホワイトデザインのローカットスニーカーで、スタイルと快適さを両立しています。テクスチャーソールとサイドパネルのメタルアイレットが特徴です。",
    "low top sneakers in suede material with a contrasting rubber toe cap and waffle-pattern sole. the footwear features a minimalist design ideal for casual outings": "スエード素材のローカットスニーカーで、コントラストのラバートゥキャップとワッフル柄のソールが特徴です。ミニマルなデザインでカジュアルな外出に最適です。",
    "low top sneakers with a sleek design and gum soles, featuring a combination of leather and suede panels. these shoes offer a minimalist yet sophisticated look, ideal for casual wear": "スリークなデザインとガムソールが特徴のローカットスニーカーで、レザーとスエードパネルを組み合わせています。ミニマルながら洗練された印象で、カジュアルな着こなしに最適です。",
    "low top sneakers with a sleek design featuring a black leather upper and white rubber sole. the shoes offer a classic lace-up closure with metal eyelets and distinctive side detailing": "ブラックレザーのアッパーとホワイトラバーソールが特徴のスリークなローカットスニーカーです。クラシックなレースアップ留めとメタルアイレット、個性的なサイドディテールを備えています。",
    "low top sneakers with a sleek metallic finish, featuring a textured design and lace-up closure. these shoes offer a modern style with unique detailing": "スリークなメタリック仕上げが特徴のローカットスニーカーで、テクスチャーデザインとレースアップ留めを備えています。個性的なディテールでモダンなスタイルです。",
    "mules featuring a minimalist suede design with a slip-on style. these shoes offer a comfortable fit with a durable sole for casual wear": "ミニマルなスエードデザインとスリッポンスタイルが特徴のミュールです。快適なフィットと耐久性のあるソールで、カジュアルな着こなしに最適です。",
    "necklace featuring a modern pendant design with a metallic finish, adding a sleek touch to any outfit. the chain is delicate, enhancing the minimalist aesthetic": "モダンなペンダントデザインとメタリック仕上げが特徴のネックレスで、コーディネートにスリークな印象を添えます。繊細なチェーンがミニマルな美意識を高めています。",
    "polished loafers featuring a shiny gold finish with a smooth texture. the design includes a penny strap across the upper, offering a classic and elegant appearance": "グロッシーなゴールド仕上げとなめらかな質感が特徴の洗練されたローファーです。アッパーにペニーストラップをあしらい、クラシックでエレガントな印象です。",
    "polo shirt with a simple design featuring a logo patch and a classic collar. its sleek style makes it ideal for everyday wear or casual outings": "シンプルなデザインのポロシャツで、ロゴパッチとクラシックな襟が特徴です。スリークなスタイルで日常使いやカジュアルな外出に最適です。",
    "pouch made of brown leather with an adjustable strap and knot details on the sides. the surface has a distressed finish, giving it a rugged appearance": "調節可能なストラップとサイドのノットディテールが特徴のブラウンレザーのポーチです。表面にダメージ加工を施し、ラギッドな印象です。",
    "shirt dress with a relaxed fit, featuring subtle vertical pinstripes. designed with long sleeves and a classic pointed collar, offering a laid-back yet polished look": "リラックスフィットのシャツドレスで、さりげない縦のピンストライプが特徴です。長袖とクラシックなポインテッドカラーで、リラックスしながらも洗練された印象です。",
    "shirt with bold vertical stripes in multiple colors, including green, blue, and red. it features a button-up front and a pointed collar, offering a fashionable yet classic look": "グリーン・ブルー・レッドを含む大胆なマルチカラーの縦ストライプが特徴のシャツです。ボタンアップフロントとポインテッドカラーで、ファッショナブルながらクラシックな印象です。",
    "shoes featuring a glossy finish with intricate woven detailing across the vamp. the footwear is designed with a lace-up closure for a classic look": "グロッシーな仕上げと精巧な織りディテールがヴァンプに施されたシューズです。レースアップ留めでクラシックな印象です。",
    "shorts with a casual design featuring an elastic waistband and front button closure. these shorts are adorned with a small embroidered patch logo on the left leg": "カジュアルなデザインのショーツで、ゴム仕立てのウエストとフロントボタン留めが特徴です。左裾に小さめの刺繍パッチロゴをあしらっています。",
    "shorts with a relaxed fit and a practical design. featuring a knee-length cut and side flap pocket with a logo patch. ideal for casual outings": "リラックスフィットと実用的なデザインのショーツです。膝丈カットとロゴパッチ付きのサイドフラップポケットが特徴で、カジュアルな外出に最適です。",
    "shorts with elastic waistband and drawstring closure, designed for a casual fit. the fabric offers a clean and minimalistic look suitable for versatile styling": "ゴム仕立てのウエストとドローストリング留めが特徴のショーツで、カジュアルなフィットです。素材がすっきりとしたミニマルな印象で、様々なスタイリングに合わせやすい一枚です。",
    "shoulder bag with crinkled leather texture and metallic accents, featuring a distinctive logo on the front flap. the bag has a detachable chain strap, offering versatility in styling": "クリンクル加工のレザーの質感とメタリックアクセントが特徴のショルダーバッグで、フロントフラップに個性的なロゴをあしらっています。取り外し可能なチェーンストラップで、様々なスタイリングに対応します。",
    "sleeveless tank top made from a ribbed fabric. featuring a high round neckline and a small embroidered logo on the chest": "リブ素材のノースリーブタンクトップです。ハイラウンドネックラインと胸元に小さめの刺繍ロゴをあしらっています。",
    "slides featuring a sleek design with intricate knot detailing on the upper. made from high-quality leather, these slides provide both style and comfort": "スリークなデザインとアッパーの精巧なノットディテールが特徴のスライドサンダルです。上質なレザー素材で、スタイルと快適さを両立しています。",
    "socks featuring a ribbed texture and split-toe design, ideal for comfortable wear. crafted with a balanced blend of materials for durability and flexibility": "リブ仕立ての質感とスプリットトゥデザインが特徴のソックスで、快適な着心地です。耐久性としなやかさをバランスよく両立した素材です。",
    "socks in a muted tone with a textured finish and split-toe design. these socks are crafted for comfort and style, ideal for everyday wear": "落ち着いたトーンとテクスチャー仕上げ、スプリットトゥデザインが特徴のソックスです。快適さとスタイルを兼ね備え、日常使いに最適です。",
    "streamlined, full-length skirt with a minimalist aesthetic paired with utilitarian elements. the skirt features practical pockets and a smooth, sleek texture, creating a modern and versatile look": "すっきりとしたフルレングスのスカートで、ミニマルな美意識とユーティリティ的なエレメントを融合しています。実用的なポケットとなめらかでスリークな質感で、モダンで着回しやすい印象です。",
    "structured silhouette with a high-neck collar and a front zip closure, offering a modern and minimalist appearance. the fabric choice gives it a sleek, professional look suitable for versatile styling": "ハイネックカラーとフロントジップ留めが特徴の構築感のあるシルエットで、モダンでミニマルな印象です。素材選びがスリークでプロフェッショナルな印象を演出し、様々なスタイリングに合わせやすい一枚です。",
    "sunglasses with a classic tortoiseshell pattern, featuring round lenses and a sturdy frame. these sunglasses offer a stylish look with subtle gold detailing on the temples": "クラシックなべっ甲柄が特徴のサングラスで、ラウンドレンズとしっかりとしたフレームを備えています。テンプルにさりげないゴールドディテールをあしらい、スタイリッシュな印象です。",
    "sweater crafted with a textured fabric and featuring a distinctive logo patch on the sleeve. this piece offers a comfortable fit with a classic crew neck design, ideal for cooler weather": "テクスチャー素材で仕立てたセーターで、袖に個性的なロゴパッチをあしらっています。クラシックなクルーネックデザインで快適なフィットを実現し、肌寒い季節に最適です。",
    "sweater with a classic design and buttoned placket, featuring a ribbed hem and cuffs. the sweater has a unique arm patch detail, providing a modern touch": "クラシックなデザインとボタン付き前立てが特徴のセーターで、リブ仕立ての裾と袖口を備えています。個性的なアームパッチディテールがモダンな印象を添えます。",
    "sweater with a crew neck design, featuring a subtle patch detail on the sleeve. this garment offers a sleek and modern look for casual occasions": "クルーネックデザインのセーターで、袖にさりげないパッチディテールをあしらっています。スリークでモダンな印象で、カジュアルなシーンに最適です。",
    "sweater with a high turtleneck design, showcasing a loose fit. the garment features ribbed cuffs and hem, adding texture and comfort": "ハイタートルネックデザインのセーターで、ゆったりとしたフィットです。リブ仕立ての袖口と裾が質感と快適さを添えています。",
    "sweater with a simple knit pattern and a subtle branded patch on the sleeve. the design includes ribbed cuffs and hem for a comfortable fit": "シンプルなニット柄のセーターで、袖にさりげないブランドパッチをあしらっています。リブ仕立ての袖口と裾で快適なフィットです。",
    "sweater with a sleek turtleneck design, presenting a modern and minimalist look. features a logo patch on the upper sleeve, adding a subtle brand detail": "スリークなタートルネックデザインのセーターで、モダンでミニマルな印象です。袖上部にロゴパッチをあしらい、さりげないブランドディテールを添えています。",
    "sweater with a textured knit pattern and a classic polo collar design, featuring a subtle side logo patch detail. this long-sleeved piece is crafted for a sleek and understated appearance": "テクスチャーニット柄とクラシックなポロカラーデザインが特徴のセーターで、サイドにさりげないロゴパッチをあしらっています。長袖でスリークかつ控えめな印象に仕立てています。",
    "sweatshirt featuring a classic silhouette with a subtle logo patch on the left sleeve. designed for casual wear, this piece offers a comfortable fit and minimalistic style": "クラシックなシルエットのスウェットシャツで、左袖にさりげないロゴパッチをあしらっています。カジュアルな着こなしに最適で、快適なフィットとミニマルなスタイルです。",
    "sweatshirt with a minimalist design, featuring a distinct logo patch on the sleeve. the garment offers a comfortable fit and ribbed cuffs, suitable for casual wear": "ミニマルなデザインのスウェットシャツで、袖に個性的なロゴパッチをあしらっています。快適なフィットとリブ仕立ての袖口で、カジュアルな着こなしに最適です。",
    "sweatshirt with a minimalistic design, featuring a patch logo on the sleeve. this garment has a round neckline and long sleeves, offering a relaxed fit for casual style": "ミニマルなデザインのスウェットシャツで、袖にパッチロゴをあしらっています。ラウンドネックラインと長袖で、リラックスしたカジュアルスタイルです。",
    "sweatshirt with a relaxed fit, featuring a round neckline and ribbed cuffs. the garment includes a detachable logo badge on the left sleeve for a distinctive touch": "リラックスフィットのスウェットシャツで、ラウンドネックラインとリブ仕立ての袖口が特徴です。左袖に取り外し可能なロゴバッジをあしらい、個性的な印象を添えています。",
    "sweatshirt with a simple logo design on the chest. features long sleeves and a relaxed fit for casual comfort": "胸元にシンプルなロゴデザインを施したスウェットシャツです。長袖とリラックスフィットで、カジュアルな快適さを実現しています。",
    "swim shorts featuring a crinkled texture and adjustable waistband, designed for comfortable wear. the shorts display a subtle logo patch, adding a stylish touch": "クリンクル加工の質感と調節可能なウエストバンドが特徴のスイムショーツです。さりげないロゴパッチがスタイリッシュな印象を添えます。",
    "t-shirt with a modern design, offering a simple yet stylish aesthetic. the shirt features a subtle color and a relaxed fit, suitable for everyday wear": "モダンなデザインのTシャツで、シンプルながらスタイリッシュな印象です。さりげないカラーとリラックスフィットで、日常使いに最適です。",
    "t-shirt in soft fabric with a subtle logo patch on the chest. its relaxed fit and short sleeves offer casual comfort": "柔らかな素材のTシャツで、胸元にさりげないロゴパッチをあしらっています。リラックスフィットと半袖で、カジュアルな快適さです。",
    "t-shirt with a minimalist design, featuring branding on the chest. the garment has short sleeves and a relaxed fit, suitable for casual wear": "ミニマルなデザインのTシャツで、胸元にブランドロゴをあしらっています。半袖とリラックスフィットで、カジュアルな着こなしに最適です。",
    "t-shirt with a minimalistic design and a solid color, ideal for everyday casual wear. the t-shirt features a straight cut and short sleeves, offering a comfortable fit": "ミニマルなデザインと無地カラーが特徴のTシャツで、日常のカジュアルな着こなしに最適です。ストレートカットと半袖で快適なフィットです。",
    "t-shirt with a simple design featuring a logo patch on the chest. made for everyday casual wear with a relaxed and comfortable fit": "シンプルなデザインのTシャツで、胸元にロゴパッチをあしらっています。リラックスして快適なフィットで、日常のカジュアルな着こなしに最適です。",
    "tank top with a straight cut and a scoop neckline, crafted in a ribbed knit texture. this versatile piece is designed for comfort and style, suitable for layering or wearing alone": "ストレートカットとスクープネックラインが特徴のタンクトップで、リブニットの質感に仕立てています。快適さとスタイルを兼ね備え、レイヤードにも単品使いにも最適です。",
    "tecuatl track pant redefines the cargo silhouette with sculptural precision. crafted from a premium cotton-elastane blend, this piece combines comfort with the brand's signature architectural edge. designed to elevate everyday dressing, it merges technical detailing with an unmistakably avant-garde attitude": "Tecuatl Track Pantは、カーゴシルエットを彫刻的な精密さで再解釈。上質なコットン・エラスタンブレンド素材が快適さとブランドならではのアーキテクチュラルな個性を両立し、テクニカルなディテールとアバンギャルドな姿勢を融合しています。",
    "the balenciaga hybrid tailored pants is a pair of wide-leg pants featuring a sleek, minimalist design with a loose fit. these pants highlight a solid black color and a comfortable waistband for everyday wear": "バレンシアガのHybrid Tailored Pantsは、スリークでミニマルなデザインのワイドレッグパンツです。無地のブラックカラーと快適なウエストバンドで、日常使いに最適です。",
    "the fendi crewneck monogram t-shirt is a t-shirt in slate blue with a crew neck and short sleeves. it has a small circular chest logo, a square woven patch at the back neck. and a straight bottom hem for a fitted look": "フェンディのCrewneck Monogram Tシャツは、スレートブルーのクルーネック半袖Tシャツです。胸元に小さめの円形ロゴ、バックネックにスクエアの織りパッチをあしらい、ストレートな裾でフィット感のある印象です。",
    "the fendi ff jacquard shirt has a relaxed fit with a boxy silhouette, offering a contemporary and comfortable aesthetic. the fabric features a textured, subtle grid pattern, adding depth and interest to the overall look. ideal for modern, casual styling with a touch of sophistication": "フェンディのFF Jacquard Shirtは、ボクシーシルエットのリラックスフィットで、コンテンポラリーで快適な印象です。素材にさりげないグリッド柄のテクスチャーを施し、奥行きを添えています。",
    "the loewe campo flap back loafer is a loafer with a glossy croc-embossed vamp and a smooth black heel counter. it features a penny-strap, moc-toe stitching and a low stacked heel for a refined silhouette": "ロエベのCampo Flap Back Loaferは、グロッシーなクロコ型押しのヴァンプとなめらかなブラックのヒールカウンターが特徴のローファーです。ペニーストラップ、モックトゥステッチ、ロースタックヒールで洗練されたシルエットです。",
    "the rick owens mid calf socks are soft, cotton-rich socks featuring a ribbed upper design for a comfortable fit. branding text is clearly visible on the foot section, adding a modern touch to the classic style": "リック オウエンスのMid Calf Socksは、コットンをたっぷり使った柔らかなソックスで、リブ仕立てのアッパーが快適なフィットを実現しています。足の甲にブランドテキストをあしらい、クラシックなスタイルにモダンな印象を添えています。",
    "top handle bag crafted in rich brown leather with sleek metallic accents. the bag features dual top handles and a detachable strap for versatile carrying options": "深みのあるブラウンレザーで仕立てたトップハンドルバッグで、スリークなメタリックアクセントが特徴です。2本のトップハンドルと取り外し可能なストラップで、様々な持ち方に対応します。",
    "tote bag in smooth leather design, featuring gold-tone hardware and a turn-lock closure. its minimalistic yet elegant appearance is suitable for various occasions": "なめらかなレザーデザインのトートバッグで、ゴールドトーンの金具とターンロック留めが特徴です。ミニマルながらエレガントな印象で、様々なシーンに合わせやすい一枚です。",
    "upper: 100% calf leather; contrast: 100% calf leather; lining: 100% cotton; inside: 100% calf leather; sole: 100% rubber": "アッパー:カーフレザー100%、コントラスト:カーフレザー100%、裏地:コットン100%、内側:カーフレザー100%、ソール:ラバー100%",
    "wide-leg jeans with a deep indigo wash, designed for a relaxed fit. they feature classic five-pocket styling and visible rivets, ideal for a casual look": "ディープインディゴウォッシュのワイドレッグジーンズで、リラックスフィットに仕立てています。クラシックな5ポケットスタイリングと見えるリベットで、カジュアルな印象です。",
    "wide-leg jeans with classic blue denim, showcasing a relaxed style. these jeans feature a button and zip closure and visible stitching details": "クラシックなブルーデニムのワイドレッグジーンズで、リラックスしたスタイルです。ボタン&ジップ留めと見えるステッチディテールが特徴です。",
    "wide-leg pants in a sleek, tailored design, perfect for a polished look. these pants feature a high-rise waist and crisp pleats for added sophistication": "スリークでテーラードなデザインのワイドレッグパンツで、洗練された印象に最適です。ハイライズウエストとクリスプなプリーツが上品さを添えています。",
    "wide-leg pants with a sleek design featuring unique zipper and rivet details. the trousers offer a modern yet classic appeal, ideal for both casual and formal settings": "スリークなデザインのワイドレッグパンツで、個性的なジップとリベットディテールが特徴です。モダンながらクラシックな魅力で、カジュアル・フォーマル両方のシーンに最適です。",
    "zip-up with a clean design that features a subtle logo patch on the arm for a modern look. the garment includes practical elements like drawstring accents": "すっきりとしたデザインのジップアップで、アームにさりげないロゴパッチをあしらいモダンな印象です。ドローストリングアクセントなど実用的なエレメントを備えています。",
    "zip-up with a sleek design and high collar, featuring functional front pockets. the garment is ideal for casual layering": "スリークなデザインとハイカラーが特徴のジップアップで、機能的なフロントポケットを備えています。カジュアルなレイヤードに最適です。",
    "zip-up hoodie featuring a relaxed fit with a drawstring hood. ideal for casual occasions, this versatile piece offers comfort and style": "リラックスフィットとドローストリング付きフードが特徴のジップアップフーディーです。カジュアルなシーンに最適で、快適さとスタイルを兼ね備えています。",
    "extreme low represent the designer's signature minimalist aesthetic. crafted from premium black leather, these low-top sneakers feature distinctive architectural lines. perfect for the modern wardrobe seeking avant-garde sophistication": "Extreme Lowは、デザイナーならではのミニマルな美意識を体現しています。上質なブラックレザー素材で、個性的なアーキテクチュラルなラインが特徴のローカットスニーカーです。",
    "rubber island injected in the leather outsole for better grip": "グリップ力を高めるラバーアイランドをレザーアウトソールに注入",
})


_ENGLISH_BULLET_TRANSLATIONS.update({
    # labelsfashion.com round 2 continued: leading (first-paragraph) sentences
    # from the same fresh re-collection batch.
    'balenciaga boots redefine luxury footwear with these striking furry sl designs. featuring synthetic faux fur texture and sparkling rhinestone details. crafted to make bold fashion statements while ensuring comfort': 'バレンシアガのFurry SLデザインのブーツです。合成のフェイクファーの質感ときらめくラインストーンディテールで、快適さを兼ね備えた存在感のある一足です。',
    'balenciaga jackets redefine contemporary luxury with this tailored tracksuit. crafted from premium linen-cotton blend for breathable comfort. the structured silhouette offers modern sophistication': 'バレンシアガのテーラードトラックスーツジャケットです。上質なリネン・コットンブレンド素材で通気性の良い快適さを実現。構築感のあるシルエットがモダンな洗練さを演出します。',
    'balenciaga shirts redefine contemporary elegance with this semi-fitted long sleeve design. crafted from premium 100% cotton, this piece features a sophisticated cropped fit. perfect for the modern woman seeking refined luxury in everyday essentials': 'バレンシアガのセミフィットの長袖シャツです。上質な100%コットン素材で、洗練されたクロップドフィットが特徴です。',
    "balenciaga bomber jackets redefine urban streetwear with this distinctive shrunk hooded workwear parka. crafted from premium 100% cotton, this cropped design features an intentionally distressed finish. the piece showcases balenciaga's signature rebellious aesthetic through its worn-out effect": 'バレンシアガのシュランクフード付きワークウェアパーカーです。上質な100%コットン素材のクロップドデザインで、意図的なダメージ加工を施し、ブランドならではのレベリアスな美意識を表現しています。',
    'balenciaga cargo pants redefine contemporary streetwear with bold design elements. featuring a striking white script detail and relaxed silhouette. crafted from premium polyamide for durability and comfort': 'バレンシアガのカーゴパンツです。大胆なホワイトの筆記体ロゴディテールとリラックスしたシルエットが特徴。上質なポリアミド素材で耐久性と快適さを実現しています。',
    'balenciaga heels redefine luxury footwear with the avenue bootie. this sophisticated design features premium craftsmanship and modern elegance. perfect for elevating any contemporary wardrobe with distinctive style': 'バレンシアガのAvenue Bootieです。上質な仕立てとモダンなエレガンスを兼ね備えた洗練されたデザインで、個性的なスタイルでワードローブを格上げします。',
    'balenciaga straight pants combine timeless elegance with contemporary comfort. crafted from premium 100% cotton in sophisticated dark brown and black colorway. these luxury casual pants feature impeccable tailoring perfect for modern wardrobes': 'バレンシアガのストレートパンツです。上質な100%コットン素材をダークブラウン&ブラックのカラーリングで仕立て、完璧なテーラリングが特徴です。',
    'balenciaga sweaters redefine contemporary luxury with this back-to-front design. featuring a sophisticated high turtleneck and relaxed silhouette, this piece embodies effortless elegance. crafted from premium cotton blend, it delivers exceptional comfort and style': 'バレンシアガのBack-To-Frontデザインのセーターです。洗練されたハイタートルネックとリラックスしたシルエットが特徴。上質なコットンブレンド素材で優れた着心地とスタイルを実現しています。',
    'balenciaga track pants combine luxury streetwear with contemporary comfort. featuring a distinctive logo patch and wide-leg silhouette, these cargo pants elevate casual styling. crafted from a premium cotton-polyamide blend with polyester lining for durability': 'バレンシアガのトラックパンツです。個性的なロゴパッチとワイドレッグシルエットのカーゴパンツで、カジュアルスタイリングを格上げします。上質なコットン・ポリアミドブレンド素材にポリエステルの裏地で耐久性を実現しています。',
    'balenciaga wide-leg pants showcase impeccable tailoring in premium wool construction. these sophisticated trousers feature a sleek silhouette perfect for modern elegance. crafted from luxurious materials, they deliver both comfort and refined style': 'バレンシアガのワイドレッグパンツです。上質なウール素材で完璧な仕立てを施し、スリークなシルエットがモダンなエレガンスを演出します。',
    'bottega veneta low top sneakers redefine sporty luxury through the orbit design. featuring a technical fishnet overlay, this pair combines street-ready style with refined italian craftsmanship. crafted from premium technical materials, it delivers both durability and a distinctive silhouette': 'ボッテガ ヴェネタのOrbitデザインのローカットスニーカーです。テクニカルなフィッシュネットオーバーレイが特徴で、ストリートスタイルとイタリアの洗練された仕立てを融合しています。',
    "discover the epitome of effortless elegance with loewe blouses. this short sleeve draped shirt features premium cotton construction. crafted to embody the brand's signature minimalist sophistication": 'ロエベの半袖ドレープシャツです。上質なコットン素材で、ブランドならではのミニマルな洗練さを体現しています。',
    'discover the refined elegance of jil sander blouses with this wool poplin shirt. featuring a distinctive crinkled texture, this piece embodies minimalist luxury. crafted to perfection, it offers effortless sophistication for the modern wardrobe': 'ジル サンダーのウールポプリンシャツです。個性的なクリンクル加工の質感が特徴で、ミニマルなラグジュアリーを体現しています。',
    "loewe bomber jackets bring understated luxury to your wardrobe, featuring a streamlined silhouette crafted from premium cotton. this navy zip-up design is engineered for versatility. perfect for elevating both casual and refined ensembles, it embodies loewe's signature blend of craftsmanship and minimalist design": 'ロエベのボンバージャケットです。上質なコットン素材ですっきりとしたシルエットに仕立てたネイビーのジップアップデザインで、ブランドならではの仕立てとミニマルなデザインを体現しています。',
    'loewe flats reach a new benchmark of understated luxury with the rambla boatshoe. crafted from textured calfskin, this design pairs a minimalist silhouette with everyday versatility. featuring a lace-up front and a soft rubber sole, it is designed to move effortlessly from day to night': 'ロエベのRambla Boatshoeです。テクスチャー加工のカーフスキン素材でミニマルなシルエットに仕立て、フロントレースアップと柔らかなラバーソールを備えています。',
    "loewe midi dresses reach a new pinnacle of refinement with this draped short-sleeved dress. crafted from a luxurious cotton-silk blend, it features soft draping that skims the body with quiet elegance. perfect for those seeking understated sophistication, this piece embodies loewe's mastery of form and fabric": 'ロエベのドレープ半袖ミディドレスです。上質なコットン・シルクブレンド素材で、体に沿う柔らかなドレープが上品なエレガンスを演出します。',
    'loewe scarves define understated luxury, and this 28x180 piece is no exception. crafted from a soft wool-cashmere blend, it offers exceptional warmth without bulk. featuring a generous woven silhouette, it drapes beautifully over coats, blazers, or knitwear': 'ロエベの28x180スカーフです。柔らかなウール・カシミヤブレンド素材で、かさばらずに優れた暖かさを実現。コートやジャケット、ニットの上に美しくドレープします。',
    'loewe sweaters represent a refined approach to everyday luxury knitwear. this crewneck design is crafted from a soft cotton-wool blend. featuring delicate viscose embroidery, it brings understated elegance to any wardrobe': 'ロエベのクルーネックセーターです。柔らかなコットン・ウールブレンド素材に繊細なビスコース刺繍をあしらい、上品なエレガンスを添えています。',
    'loewe t-shirts represent the pinnacle of understated luxury essentials. this regular fit t-shirt is crafted from a soft cotton-polyamide blend. it is designed to deliver everyday comfort with an elevated finish': 'ロエベのレギュラーフィットTシャツです。柔らかなコットン・ポリアミドブレンド素材で、上質な仕上がりの日常の快適さを実現しています。',
    'loewe blazers redefine modern sophistication with this tailored jacket. featuring an asymmetrical front closure and sleek silhouette. crafted from premium viscose blend for exceptional comfort': 'ロエベのテーラードジャケットです。アシンメトリーなフロント留めとスリークなシルエットが特徴。上質なビスコースブレンド素材で優れた着心地を実現しています。',
    'loewe brooches showcase exceptional craftsmanship with this striking anagram brooch. featuring palladium-plated brass construction, this luxury accessory elevates any ensemble. designed to make a sophisticated statement while maintaining timeless appeal': 'ロエベのアナグラムブローチです。パラジウムコーティングの真鍮素材で、コーディネートを格上げする存在感のあるアクセサリーです。',
    'loewe cargo jeans showcase sophisticated streetwear design. featuring a relaxed silhouette with detailed embroidery. crafted from premium cotton denim for lasting comfort': 'ロエベのカーゴジーンズです。リラックスしたシルエットに刺繍ディテールをあしらい、上質なコットンデニム素材で快適な着心地を実現しています。',
    'loewe cargo pants combine luxury craftsmanship with utilitarian design. featuring premium cotton construction and leather trim details. perfect for the modern gentleman seeking elevated casual wear': 'ロエベのカーゴパンツです。上質なコットン素材にレザートリムディテールをあしらい、ラグジュアリーな仕立てとユーティリティ性を融合しています。',
    'loewe cargo pants redefine utility dressing with sophisticated craftsmanship. featuring premium cotton construction, these elevated cargo jeans blend functionality with luxury. perfect for the modern woman seeking versatile designer denim': 'ロエベのカーゴジーンズです。上質なコットン素材で機能性とラグジュアリーを融合。着回しやすいデザイナーズデニムです。',
    'loewe crossbody bags showcase exceptional craftsmanship in this convertible sling design. crafted from premium black leather, this versatile piece transitions seamlessly from day to evening wear. the adjustable strap featuring bold logo detailing ensures both comfort and brand recognition': 'ロエベのコンバーチブルスリングデザインのクロスボディバッグです。上質なブラックレザー素材で、デイ・イブニング問わず活躍する着回しやすい一枚。大胆なロゴディテール入りの調節可能なストラップが特徴です。',
    'loewe flats showcase sophisticated craftsmanship in the campo derby silhouette. crafted from premium calfskin leather, these elegant shoes feature refined detailing. perfect for discerning gentlemen seeking timeless luxury footwear': 'ロエベのCampo Derbyシルエットのフラットシューズです。上質なカーフスキンレザー素材で、洗練されたディテールが特徴のエレガントなシューズです。',
    "loewe flats showcase the brand's mastery of spanish leather craftsmanship. featuring a sophisticated boatshoe silhouette with contemporary refinement. perfect for the modern woman seeking timeless elegance": 'ロエベのボートシューズシルエットのフラットシューズです。スペインの卓越したレザー職人技とコンテンポラリーな洗練さを体現しています。',
    'loewe leather jackets represent the pinnacle of spanish craftsmanship and minimalist design. this zip-up jacket is crafted from premium 100% calfskin leather. featuring clean lines and understated elegance, it embodies modern luxury': 'ロエベのジップアップレザージャケットです。上質な100%カーフスキンレザー素材で、すっきりとしたラインと上品なエレガンスがモダンなラグジュアリーを体現しています。',
    'loewe low top sneakers redefine contemporary luxury footwear with their distinctive shearling exterior. featuring embroidered details and premium craftsmanship, these ballet runner 2.0 sneakers blend comfort with sophisticated style. perfect for the modern woman who values both elegance and versatility': 'ロエベのBallet Runner 2.0ローカットスニーカーです。個性的なムートンの表面と刺繍ディテールが特徴で、快適さと洗練されたスタイルを両立しています。',
    'loewe sweaters showcase exceptional craftsmanship in this draped wool design. featuring an elegant silhouette crafted from premium materials. perfect for sophisticated layering throughout the season': 'ロエベのドレープウールセーターです。上質な素材でエレガントなシルエットに仕立て、季節を通じた洗練されたレイヤードに最適です。',
    'loewe tank tops redefine minimalist luxury with this anagram design. crafted from a premium ribbed viscose blend, this sleeveless essential features the iconic embroidered logo. perfect for elevated casual styling throughout the warmer seasons': 'ロエベのAnagramデザインのタンクトップです。上質なリブビスコースブレンド素材にアイコニックな刺繍ロゴをあしらったベーシックアイテムです。',
    "loewe tote bags reach a new level of refinement with the anagram basket small. featuring the house's iconic anagram motif, this piece blends artisanal craft with modern ease. designed to transition effortlessly from day to evening, it embodies loewe's signature blend of heritage and innovation": 'ロエベのAnagram Basket Smallです。ブランドを象徴するAnagramモチーフをあしらい、職人技とモダンな快適さを融合しています。',
    'loewe wide-leg pants redefine contemporary denim with sophisticated spanish craftsmanship. featuring a relaxed silhouette and integrated belt detail, these jeans blend comfort with luxury. crafted from premium cotton blend for exceptional quality and durability': 'ロエベのワイドレッグデニムです。リラックスしたシルエットと一体型ベルトディテールが特徴。上質なコットンブレンド素材で優れた品質と耐久性を実現しています。',
    'loewe wide-leg pants redefine luxury comfort with their distinctive barrel silhouette. crafted from premium 100% leather, these trousers showcase exceptional spanish craftsmanship. perfect for the modern woman seeking sophisticated ease': 'ロエベのワイドレッグパンツです。個性的なバレルシルエットで、上質な100%レザー素材がスペインの卓越した職人技を物語っています。',
    'maison margiela bomber jackets redefine sleek outerwear with a shiny, statement finish. this sportsjacket is crafted from a smooth polyamide body designed to catch the light. featuring a front zipper closure and ribbed detailing, it blends utilitarian function with refined margiela craftsmanship': 'メゾン マルジェラのスポーツジャケットです。光沢のあるなめらかなポリアミド素材で、フロントジップ留めとリブディテールがユーティリティ性と洗練された仕立てを融合しています。',
    "maison margiela cropped pants redefine tailored ease with an avant-garde silhouette. featuring an asymmetric wrap front and structured knee-length cut, this culotte-style short brings signature deconstructed detailing to a versatile bottom. crafted from premium cotton, the piece embodies maison margiela's reputation for conceptual, wearable design": 'メゾン マルジェラのキュロットです。アシンメトリーなラップフロントと構築感のある膝丈カットが特徴で、上質なコットン素材でブランドならではの脱構築的なデザインを体現しています。',
    "maison margiela shirts define understated luxury, and this long-sleeved piece is no exception. featuring subtle vertical pinstripes and a relaxed silhouette, it captures the house's signature deconstructed elegance. crafted from a refined cotton-silk blend, it brings a laid-back sophistication to any wardrobe": 'メゾン マルジェラの長袖シャツドレスです。さりげない縦のピンストライプとリラックスしたシルエットが、ブランドならではの脱構築的なエレガンスを体現。上質なコットン・シルクブレンド素材です。',
    "maison margiela cardigans represent the pinnacle of contemporary knitwear design. featuring the brand's signature 4-stitch detailing and round neckline. crafted from premium 100% wool for exceptional comfort and durability": 'メゾン マルジェラのカーディガンです。ブランドを象徴するFour Stitchesディテールとラウンドネックラインが特徴。上質な100%ウール素材で優れた着心地と耐久性を実現しています。',
    'maison margiela socks bring understated luxury to everyday layering. this bootleg style is crafted with a signature split-toe silhouette. featuring a ribbed knit, it delivers both comfort and directional design': 'メゾン マルジェラのソックスです。ブランドを象徴するスプリットトゥシルエットで、リブニットが快適さと個性的なデザインを両立しています。',
    "rick owens blouses redefine contemporary luxury with this cropped hooded knit t-shirt. crafted from a premium viscose-silk blend, this piece embodies the designer's signature avant-garde aesthetic. the second-skin fit creates a sleek silhouette perfect for modern wardrobes": 'リック オウエンスのクロップドフード付きニットTシャツです。上質なビスコース・シルクブレンド素材で、デザイナーならではのアバンギャルドな美意識を体現。セカンドスキンフィットでスリークなシルエットです。',
    'rick owens blouses showcase avant-garde design through the larry fogpocket shirt. featuring a striking mixed color aesthetic with printed text graphics. crafted from premium viscose-cupro blend for luxurious comfort': 'リック オウエンスのLarry Fogpocketシャツです。印象的なミックスカラーとテキストプリントグラフィックが特徴。上質なビスコース・キュプラブレンド素材で贅沢な着心地です。',
    "rick owens bomber jackets redefine contemporary outerwear with avant-garde sophistication. this secchia flight bomber features glossy polyamide construction and architectural silhouette. crafted with rick owens' signature boxy fit for modern elegance": 'リック オウエンスのSecchia Flightボンバージャケットです。光沢のあるポリアミド素材とアーキテクチュラルなシルエットが特徴で、ブランドならではのボクシーフィットがモダンなエレガンスを演出します。',
    "rick owens coats redefine contemporary luxury with this striking sail biker coat. crafted from premium polyester with cotton lining, this piece embodies the brand's signature avant-garde aesthetic. designed to make a bold statement while ensuring exceptional comfort and durability": 'リック オウエンスのSail Bikerコートです。上質なポリエステル素材にコットンの裏地を施し、ブランドならではのアバンギャルドな美意識を体現。優れた快適さと耐久性を兼ね備えています。',
    "rick owens high top sneakers redefine contemporary footwear with their distinctive architectural silhouette. crafted from premium calf leather, these statement sneakers showcase the designer's signature avant-garde aesthetic. perfect for fashion-forward individuals seeking luxury streetwear with an edge": 'リック オウエンスのハイトップスニーカーです。上質なカーフレザー素材で個性的なアーキテクチュラルなシルエットに仕立て、デザイナーならではのアバンギャルドな美意識を体現しています。',
    'rick owens low top sneakers redefine contemporary footwear with avant-garde sophistication. these extreme low sneaks feature premium black leather construction. crafted for the modern minimalist seeking elevated street style': 'リック オウエンスのExtreme Low Sneaksローカットスニーカーです。上質なブラックレザー素材で、アバンギャルドな洗練さを体現しています。',
    "rick owens low top sneakers redefine contemporary luxury footwear with avant-garde minimalism. crafted from premium suede, these sneakers feature the designer's signature architectural approach to casual wear. perfect for the discerning individual who appreciates understated elegance": 'リック オウエンスのローカットスニーカーです。上質なスエード素材で、デザイナーならではのアーキテクチュラルなアプローチをカジュアルウェアに体現しています。',
    "rick owens mini dresses showcase avant-garde design through the sl short jumpsuit. crafted from premium cupro fabric for exceptional drape and comfort. this sleeveless piece embodies the brand's signature minimalist aesthetic": 'リック オウエンスのSl Short Jumpsuitです。上質なキュプラ素材で優れたドレープ感と快適さを実現。ノースリーブでブランドならではのミニマルな美意識を体現しています。',
    "rick owens shirts redefine contemporary elegance with this sophisticated piece. crafted from premium 100% wool, this design showcases the brand's signature minimalist aesthetic. perfect for the modern woman seeking effortless sophistication": 'リック オウエンスの洗練されたシャツです。上質な100%ウール素材で、ブランドならではのミニマルな美意識を体現しています。',
    "rick owens t-shirts redefine minimalist luxury with this level t design. crafted from premium 100% cotton, this piece embodies the brand's signature aesthetic. perfect for those who appreciate understated elegance in everyday wear": 'リック オウエンスのLevel T Tシャツです。上質な100%コットン素材で、ブランドならではの美意識を体現しています。',
    "rick owens wide-leg pants showcase the designer's architectural approach to modern tailoring. crafted from premium 100% wool in sophisticated belas dust, these pants feature signature design elements. perfect for the contemporary wardrobe seeking elevated minimalism": 'リック オウエンスのワイドレッグパンツです。上質な100%ウール素材を洗練されたBelas Dustカラーで仕立て、デザイナーならではのアーキテクチュラルなアプローチを体現しています。',
    "rick owens zip-ups redefine contemporary streetwear with this premium knit windbreaker. crafted from 100% cotton, this piece features the designer's signature relaxed aesthetic. perfect for transitional weather and urban exploration": 'リック オウエンスのニットウィンドブレーカーです。100%コットン素材で、デザイナーならではのリラックスした美意識を体現しています。',
    "rick owens cargo pants redefine contemporary streetwear with architectural precision. featuring an elongated drawstring and distinctive zip details, these pants embody the brand's avant-garde aesthetic. crafted from premium cotton blend for superior comfort and durability": 'リック オウエンスのカーゴパンツです。長めのドローストリングと個性的なジップディテールがブランドならではのアバンギャルドな美意識を体現。上質なコットンブレンド素材で優れた着心地と耐久性を実現しています。',
    "rick owens cargo pants redefine tactical streetwear with their distinctive design approach. featuring multiple thigh straps and contemporary silhouette, these pants embody the brand's avant-garde aesthetic. crafted from premium cotton, they deliver both comfort and striking visual impact": 'リック オウエンスのカーゴパンツです。複数のサイストラップとコンテンポラリーなシルエットがブランドならではのアバンギャルドな美意識を体現。上質なコットン素材で快適さと存在感を両立しています。',
    "rick owens flats showcase the designer's signature minimalist aesthetic through refined suede craftsmanship. these luxury mules feature a sophisticated slip-on design perfect for the modern wardrobe. crafted from premium brown suede with meticulous attention to detail": 'リック オウエンスのミュールです。上質なブラウンスエード素材で丁寧に仕立てられ、デザイナーならではのミニマルな美意識を体現しています。',
    "rick owens tank tops showcase the designer's signature minimalist aesthetic. crafted from premium 100% wool, this piece features a distinctive ribbed knit texture. perfect for creating effortlessly sophisticated looks": 'リック オウエンスのタンクトップです。上質な100%ウール素材で、個性的なリブニットの質感がブランドならではのミニマルな美意識を体現しています。',
    "stone island beanies bring together heritage craftsmanship and modern function in one essential accessory. featuring a ribbed knit texture and the brand's iconic logo patch, this beanie is crafted from soft virgin wool. designed to keep you warm without sacrificing style, it's a versatile piece for the colder months": 'ストーンアイランドのビーニーです。リブニットの質感とブランドを象徴するロゴパッチが特徴で、柔らかなバージンウール素材で寒い季節も暖かくスタイリッシュに過ごせます。',
    "stone island bomber jackets bring a refined edge to the brand's outerwear heritage. featuring a sleek corduroy finish, this bomber is crafted from 100% cotton for a substantial, textured feel. designed to elevate everyday layering, it combines heritage detailing with a modern silhouette": 'ストーンアイランドのボンバージャケットです。スリークなコーデュロイ仕上げで、100%コットン素材がしっかりとしたテクスチャー感を実現。ブランドならではのディテールとモダンなシルエットを融合しています。',
    "stone island cargo pants bring together utilitarian design and relaxed comfort in one statement piece. crafted from soft cotton, this style is designed to move effortlessly from studio to street. featuring a considered silhouette, it embodies the brand's signature approach to elevated casualwear": 'ストーンアイランドのカーゴパンツです。柔らかなコットン素材で、ユーティリティ性とリラックスした快適さを両立した存在感のある一枚です。',
    "stone island cargo pants bring utilitarian style into refined everyday wardrobes. crafted from a premium cotton, wool, and elastane blend, these trousers combine comfort with structure. featuring the brand's iconic logo patch, they instantly elevate any casual look": 'ストーンアイランドのカーゴパンツです。上質なコットン・ウール・エラスタンブレンド素材で快適さと構築感を両立。ブランドを象徴するロゴパッチがカジュアルな着こなしを格上げします。',
    'stone island hoodies are known for elevating casual essentials, and this hoodie sweater is no exception. featuring a relaxed silhouette in a soft light blue cotton, it delivers everyday comfort with signature brand detailing. crafted from premium cotton, it is designed to become a staple in any refined wardrobe': 'ストーンアイランドのフーディーです。柔らかなライトブルーコットン素材でリラックスしたシルエットに仕立て、日常の快適さとブランドならではのディテールを両立しています。',
    "stone island hoodies represent the brand's signature blend of function and understated design. this cotton hoodie sweater features a relaxed silhouette, crafted from premium cotton for everyday comfort. designed to move seamlessly from casual outings to relaxed weekends, it's a wardrobe staple for the modern man": 'ストーンアイランドのコットンフーディーです。リラックスしたシルエットで、上質なコットン素材が日常の快適さを実現。ブランドならではの機能性とさりげないデザインを融合しています。',
    "stone island hoodies represent the pinnacle of contemporary streetwear design. this premium hoodie features the brand's signature aesthetic with modern functionality. crafted to deliver both comfort and style for the discerning wardrobe": 'ストーンアイランドのフーディーです。ブランドならではの美意識とモダンな機能性を融合し、快適さとスタイルを両立しています。',
    'stone island shorts combine italian craftsmanship with contemporary casual style. featuring premium 100% cotton construction, these shorts deliver exceptional comfort and durability. perfect for elevated streetwear looks and summer styling': 'ストーンアイランドのショーツです。上質な100%コットン素材で優れた着心地と耐久性を実現しています。',
    "stone island shorts combine effortless comfort with signature italian craftsmanship. featuring premium polyamide construction and the brand's iconic embroidered patch logo. perfect for warm-weather styling with contemporary appeal": 'ストーンアイランドのショーツです。上質なポリアミド素材にブランドを象徴する刺繍パッチロゴをあしらい、快適さとイタリアならではの仕立てを両立しています。',
    "stone island sweaters bring understated italian craftsmanship to everyday layering. this crew neck design is crafted from 100% virgin wool. featuring a signature sleeve patch that instantly signals the brand's heritage. designed to elevate casual dressing, it balances comfort with refined detailing": 'ストーンアイランドのクルーネックセーターです。100%バージンウール素材に、ブランドを象徴する袖パッチをあしらっています。',
    'stone island sweatshirts represent a benchmark for elevated casualwear, and this piece is no exception. featuring a clean, minimalist silhouette, it is crafted from soft cotton jersey for everyday comfort. the signature logo patch on the sleeve instantly signals authentic stone island craftsmanship': 'ストーンアイランドのスウェットシャツです。すっきりとしたミニマルなシルエットで、柔らかなコットンジャージー素材が日常の快適さを実現。袖にブランドを象徴するロゴパッチをあしらっています。',
    "stone island sweatshirts represent the brand's mastery of understated, technical-inspired casualwear. this piece features a subtle chest logo and a relaxed silhouette. crafted from premium cotton, it delivers everyday comfort with an elevated finish": 'ストーンアイランドのスウェットシャツです。胸元にさりげないロゴをあしらったリラックスしたシルエットで、上質なコットン素材が日常の快適さを実現しています。',
    "stone island sweatshirts represent the brand's signature approach to elevated casualwear. this piece is crafted from soft cotton with a relaxed silhouette designed for everyday comfort. featuring the iconic detachable badge, it embodies the understated technical aesthetic stone island is known for": 'ストーンアイランドのスウェットシャツです。柔らかなコットン素材でリラックスしたシルエットに仕立て、アイコニックな取り外し可能なバッジをあしらっています。',
    "stone island sweatshirts represent the brand's signature blend of function and understated style. this piece is crafted from a premium cotton-elastane blend for lasting comfort. featuring a classic crewneck silhouette, it delivers everyday versatility with a refined edge": 'ストーンアイランドのスウェットシャツです。上質なコットン・エラスタンブレンド素材で快適な着心地を実現。クラシックなクルーネックシルエットが日常使いしやすい洗練さを添えています。',
    'stone island t-shirts are known for combining understated design with technical craftsmanship, and this ss t-shirt is a perfect example. featuring a subtle chest logo patch, it is crafted from soft, breathable cotton for everyday comfort. designed to offer a relaxed fit, it delivers casual ease without sacrificing polish': 'ストーンアイランドの半袖Tシャツです。胸元にさりげないロゴパッチをあしらい、柔らかく通気性の良いコットン素材でリラックスフィットに仕立てています。',
    "stone island t-shirts are known for elevating everyday basics into refined menswear staples, and this ss t-shirt is no exception. featuring a minimalist design with signature chest branding, it embodies the brand's understated approach to luxury. crafted from soft cotton, this piece is designed to move seamlessly between casual and elevated looks": 'ストーンアイランドの半袖Tシャツです。ミニマルなデザインに胸元のブランドロゴをあしらい、柔らかなコットン素材でカジュアルから洗練された着こなしまで対応します。',
    'stone island zip-ups define effortless layering, and this cotton cardigan is a standout example. featuring a sleek silhouette and a high collar, it delivers understated sophistication. crafted from premium cotton, it balances comfort with a structured, tailored look': 'ストーンアイランドのコットンカーディガンです。スリークなシルエットとハイカラーが上品な洗練さを演出。上質なコットン素材で快適さと構築感のある仕立てを両立しています。',
    "stone island beanies represent the brand's signature blend of technical craftsmanship and understated style. this ribbed knit piece is crafted from soft virgin wool. featuring a fold-over cuff and the iconic logo patch at the front. designed to keep you warm without compromising on refined aesthetics, it's a cold-weather essential": 'ストーンアイランドのビーニーです。柔らかなバージンウール素材のリブニットで、折り返しのカフとフロントにアイコニックなロゴパッチをあしらっています。',
    "stone island caps define understated luxury for the modern wardrobe, and this baseball cap is a prime example. crafted from 100% cotton, it delivers durability alongside effortless comfort. featuring a curved brim and the brand's iconic logo patch, this piece elevates any casual look": 'ストーンアイランドのベースボールキャップです。100%コットン素材で耐久性と快適さを両立。カーブしたブリムとブランドを象徴するロゴパッチをあしらっています。',
    "stone island cargo pants showcase the brand's technical expertise through innovative design. crafted from 100% polyamide, these trousers deliver durability and performance. perfect for contemporary streetwear enthusiasts seeking functional style": 'ストーンアイランドのカーゴパンツです。100%ポリアミド素材で耐久性と機能性を実現しています。',
    'stone island hoodies represent the pinnacle of italian streetwear craftsmanship. this premium hoodie sweater features 100% cotton construction for exceptional comfort. designed to elevate your casual wardrobe with signature brand details': 'ストーンアイランドのフーディーです。100%コットン素材で優れた着心地を実現し、ブランドならではのディテールがカジュアルなワードローブを格上げします。',
    'stone island jackets are known for their innovative fabrics, and this corduroy piece is no exception. featuring a rich corduroy texture, this jacket is crafted from 100% cotton for a durable, tactile finish. designed to transition effortlessly between casual and smart-casual settings, it brings understated italian craftsmanship to your wardrobe': 'ストーンアイランドのコーデュロイジャケットです。深みのあるコーデュロイの質感で、100%コットン素材が耐久性のあるタクタイルな仕上がりを実現しています。',
    "stone island shorts showcase the brand's technical expertise through innovative design. featuring a distinctive crinkled polyamide texture, these swim shorts deliver both style and functionality. crafted from premium materials, they represent the perfect fusion of italian craftsmanship and contemporary sportswear": 'ストーンアイランドのスイムショーツです。個性的なクリンクル加工のポリアミド素材で、スタイルと機能性を両立しています。',
    "stone island sweaters represent the pinnacle of italian streetwear craftsmanship. this textured cotton sweatshirt features the brand's iconic logo patch. designed to elevate your casual wardrobe with distinctive style": 'ストーンアイランドのテクスチャーコットンスウェットシャツです。ブランドを象徴するロゴパッチをあしらい、個性的なスタイルでカジュアルなワードローブを格上げします。',
    "stone island sweaters showcase exceptional italian craftsmanship in this textured knit polo design. featuring premium cotton construction and the brand's signature attention to detail. perfect for elevated casual styling with sophisticated appeal": 'ストーンアイランドのテクスチャーニットポロです。上質なコットン素材で、ブランドならではの細部までこだわったディテールが特徴です。',
    "stone island wide-leg pants showcase the brand's signature approach to contemporary menswear. featuring a deep indigo wash and relaxed silhouette, these trousers embody effortless italian sophistication. crafted with meticulous attention to detail, they represent the perfect fusion of streetwear edge and luxury comfort": 'ストーンアイランドのワイドレッグパンツです。ディープインディゴウォッシュとリラックスしたシルエットで、イタリアならではの洗練さを体現しています。',
    'the balenciaga bel air carry all mini represents the pinnacle of luxury craftsmanship. featuring rich brown calfskin leather construction with signature metallic hardware. this versatile piece transitions seamlessly from day to evening wear': 'バレンシアガのBel Air Carry All Miniです。深みのあるブラウンカーフスキンレザー素材にシグネチャーのメタリック金具をあしらった、着回しやすい一枚です。',
    "the balenciaga carrie bowling bag small showcases the house's iconic bowling bag silhouette. crafted from premium calfskin leather, this structured piece features the brand's signature minimalist aesthetic. perfect for elevating both casual and formal ensembles with understated luxury": 'バレンシアガのCarrie Bowling Bag Smallです。上質なカーフスキンレザー素材で、ブランドを象徴するボーリングバッグシルエットに仕立てています。',
    'the balenciaga coats collection presents this distinctive hourglass cargo dress. crafted from premium 100% cotton with a relaxed fit design. perfect for contemporary luxury styling with functional elegance': 'バレンシアガのHourglass Cargo Dressです。上質な100%コットン素材でリラックスフィットに仕立てています。',
    'the balenciaga low top sneakers redefine contemporary footwear with their striking metallic finish. crafted from premium sheepskin, these sneakers feature distinctive textured detailing. perfect for elevating casual looks with luxury appeal': 'バレンシアガのローカットスニーカーです。上質なシープスキン素材に印象的なメタリック仕上げとテクスチャーディテールを施しています。',
    'the balenciaga radar slip-on sneaker represents the perfect fusion of athletic performance and luxury design. featuring a sleek pink and black colorway, this contemporary sneaker showcases innovative construction. crafted from premium materials, it delivers both style and comfort for the modern wardrobe': 'バレンシアガのRadarスリッポンスニーカーです。スリークなピンク&ブラックのカラーリングで、アスレチックな機能性とラグジュアリーなデザインを融合しています。',
    'the balenciaga rodeo hobo m represents the pinnacle of luxury tote bags. crafted from premium calf leather, this sophisticated piece features gold-tone hardware. perfect for the discerning fashion enthusiast seeking timeless elegance': 'バレンシアガのRodeo Hobo Mです。上質なカーフレザー素材にゴールドトーンの金具をあしらった洗練された一枚です。',
    "the balenciaga short-sleeve dress epitomizes modern femininity with its sophisticated baby doll silhouette. crafted from an exquisite blend of 80% wool and 20% silk, this luxury mini dress features elegant short sleeves. designed to make a statement, this piece combines balenciaga's avant-garde aesthetic with timeless elegance": 'バレンシアガの半袖ミニワンピースです。洗練されたベビードールシルエットで、上質なウール80%・シルク20%のブレンド素材が優雅な半袖を実現しています。',
    'the balenciaga heels redefine contemporary luxury footwear with architectural precision. featuring a distinctive 110mm arch and knife heel construction, these sandals blend comfort with avant-garde design. crafted from premium fabric and leather, they represent the pinnacle of modern sophistication': 'バレンシアガのサンダルです。個性的な110mmアーチとナイフヒール仕立てで、快適さとアバンギャルドなデザインを融合しています。',
    'the balenciaga shoulder bags collection showcases exceptional craftsmanship in this pamela m design. featuring crinkled lambskin leather and distinctive metallic accents, this piece embodies modern luxury. designed to elevate any ensemble with its versatile detachable chain strap': 'バレンシアガのPamela Mショルダーバッグです。クリンクル加工のラムスキンレザーと個性的なメタリックアクセントが特徴で、取り外し可能なチェーンストラップを備えています。',
    'the balenciaga wide-leg pants showcase contemporary tailoring with an oversized silhouette. crafted from premium 100% wool, these hybrid tailored pants feature minimalist design elements. perfect for the modern luxury wardrobe seeking sophisticated comfort': 'バレンシアガのHybrid Tailored Pantsです。上質な100%ウール素材でオーバーサイズシルエットに仕立て、ミニマルなデザインエレメントを取り入れています。',
    "the bottega veneta intrecciato credit card case brings understated luxury to everyday essentials. crafted from supple calfskin, it features the brand's signature woven intrecciato pattern. designed to hold your cards with a slim, minimalist silhouette, it is perfect for those who value quiet sophistication": 'ボッテガ ヴェネタのIntrecciatoカードケースです。しなやかなカーフスキン素材に、ブランドを象徴するイントレチャート編みをあしらったスリムなデザインです。',
    "the bottega veneta smashed lace up intrecciato cl redefines classic lace-up footwear. crafted from supple calfskin leather, this style showcases the house's signature intrecciato weave across the vamp. featuring a glossy finish and square toe, it brings refined texture to any wardrobe": 'ボッテガ ヴェネタのSmashed Lace Up Intrecciato CLです。しなやかなカーフスキンレザー素材で、ヴァンプにブランドを象徴するイントレチャート編みを施しています。グロッシーな仕上げとスクエアトゥが特徴です。',
    'the bottega veneta trousers lw atlantic blue denim redefine relaxed luxury denim. crafted from 100% cotton, this wide-leg silhouette brings a refined edge to classic blue denim. designed to move effortlessly from studio to street, it embodies understated italian craftsmanship': 'ボッテガ ヴェネタのAtlantic Blue Denimパンツです。100%コットン素材でワイドレッグシルエットに仕立て、クラシックなブルーデニムに洗練さを添えています。',
    'the fendi shirts collection showcases italian luxury through this ff jacquard shirt. crafted from premium linen-cotton blend, this piece features the iconic ff pattern. designed to offer contemporary sophistication with relaxed comfort': 'フェンディのFF Jacquardシャツです。上質なリネン・コットンブレンド素材に、アイコニックなFF柄をあしらっています。',
    'the fendi t-shirts collection showcases refined italian craftsmanship in this slate blue crewneck design. featuring premium 100% cotton construction and signature monogram detailing, this piece elevates casual luxury. perfect for the discerning gentleman who values understated elegance': 'フェンディのスレートブルーのクルーネックTシャツです。上質な100%コットン素材にシグネチャーのモノグラムディテールをあしらっています。',
    "the loewe anagram baggy jeans redefine relaxed denim with sculptural precision. crafted from 100% cotton, this wide-leg style features the house's signature anagram detailing. designed to move effortlessly from studio to street, it captures loewe's modern approach to denim": 'ロエベのAnagram Baggy Jeansです。100%コットン素材でワイドレッグスタイルに仕立て、ブランドを象徴するAnagramディテールをあしらっています。',
    "the loewe anagram brooch showcases the house's iconic logo in polished brass craftsmanship. this sophisticated accessory transforms any ensemble with its distinctive spanish luxury heritage. perfect for adding an elegant finishing touch to contemporary wardrobes": 'ロエベのAnagramブローチです。磨き上げられた真鍮素材にブランドを象徴するロゴをあしらった洗練されたアクセサリーです。',
    "the loewe bilbao bucket medium mix stands out among loewe crossbody bags for its refined silhouette. crafted from a rich leather and suede mix, it brings understated luxury to everyday dressing. designed to transition from day to evening, it embodies the brand's mastery of artisanal craftsmanship": 'ロエベのBilbao Bucket Medium Mixです。深みのあるレザー&スエードミックス素材で、洗練されたシルエットに仕立てています。',
    'the loewe boots collection reaches new heights with the bobine chelsea bootie. crafted from shiny calfskin leather, this pair delivers a sleek, elevated finish. featuring elastic side panels and a pull tab, it is designed to slip on with ease': 'ロエベのBobine Chelsea Bootieです。グロッシーなカーフスキンレザー素材で、ゴム仕立てのサイドパネルとプルタブで着脱しやすい仕様です。',
    "the loewe campo boat shoe represents the perfect fusion of nautical heritage and contemporary luxury. crafted from premium leather, these sophisticated flats showcase the brand's commitment to exceptional craftsmanship. designed to elevate casual elegance, they feature innovative construction details that ensure both comfort and style": 'ロエベのCampo Boat Shoeです。上質なレザー素材で、ブランドならではの卓越した仕立てを体現するフラットシューズです。',
    'the loewe campo loafer in metallic calfskin brings sophisticated glamour to your footwear collection. featuring a lustrous gold finish, these luxury loafers showcase impeccable spanish craftsmanship. perfect for elevating both casual and formal ensembles with effortless elegance': 'ロエベのメタリックカーフスキンのCampoローファーです。光沢のあるゴールド仕上げで、スペインの完璧な職人技を体現しています。',
    'the loewe cashmere ribbed beanie represents the pinnacle of luxury headwear craftsmanship. featuring premium 100% cashmere construction, this sophisticated beanie elevates any winter ensemble. designed to provide exceptional warmth while maintaining effortless elegance': 'ロエベのカシミヤリブビーニーです。上質な100%カシミヤ素材で、冬のコーディネートを格上げする洗練されたビーニーです。',
    'the loewe clutches &amp; pouches collection showcases exceptional spanish craftsmanship. this flamenco medium clutch features distressed brown leather construction. designed to transition seamlessly from day to evening occasions': 'ロエベのFlamenco Mediumクラッチです。ダメージ加工のブラウンレザー素材で、デイ・イブニング問わず活躍します。',
    "the loewe flamenco purse mini represents the pinnacle of spanish craftsmanship in clutches and pouches. featuring an intricate woven lambskin exterior and luxurious gold chain strap, this piece elevates any ensemble. crafted from premium materials, it embodies loewe's commitment to timeless elegance": 'ロエベのFlamenco Purse Miniです。精巧な織りのラムスキン表面とラグジュアリーなゴールドチェーンストラップが特徴です。',
    "the loewe keychains collection welcomes a whimsical new addition with the raccoon felt charm. featuring a finely crafted raccoon silhouette, this charm brings a playful yet luxurious touch to any bag. designed to showcase loewe's signature craftsmanship, it is perfect for elevating everyday accessories": 'ロエベのRaccoon Felt Charmです。精巧に作られたラクーンのシルエットが、バッグに遊び心とラグジュアリーな印象を添えます。',
    "the loewe puzzle edge small bag redefines what loewe crossbody bags can be. featuring the brand's signature geometric silhouette, this piece is crafted from smooth calf skin leather. designed to transition effortlessly from day to evening, it embodies quiet luxury": 'ロエベのPuzzle Edge Small Bagです。ブランドを象徴する幾何学的なシルエットで、なめらかなカーフスキンレザー素材に仕立てています。',
    'the loewe flats showcase exquisite spanish craftsmanship in every detail. featuring intricate knot detailing crafted from premium lambskin leather. these elegant mules represent the perfect fusion of comfort and luxury': 'ロエベのミュールです。精巧なノットディテールを上質なラムスキンレザー素材で仕立て、快適さとラグジュアリーを融合しています。',
    'the loewe flats showcase exquisite craftsmanship through their signature knotted strap design. crafted from premium lambskin, these elegant mules epitomize modern luxury. perfect for the discerning woman who values both comfort and sophistication': 'ロエベのミュールです。ブランドを象徴するノットストラップデザインを上質なラムスキン素材で仕立てています。',
    'the loewe flats showcase sophisticated craftsmanship in the campo flap back loafer design. featuring premium croc-embossed leather and classic penny-strap detailing, these luxury loafers elevate any ensemble. designed to bridge formal and casual styling with effortless elegance': 'ロエベのCampo Flap Back Loaferです。上質なクロコ型押しレザー素材にクラシックなペニーストラップディテールをあしらっています。',
    'the loewe shoulder bags collection showcases exceptional craftsmanship in this bilbao bucket medium design. featuring smooth calfskin exterior and luxurious suede lining, this piece embodies timeless elegance. designed to elevate any ensemble with sophisticated spanish leather artistry': 'ロエベのBilbao Bucket Mediumショルダーバッグです。なめらかなカーフスキンの表面とラグジュアリーなスエードの裏地が特徴です。',
    'the loewe sunglasses showcase timeless sophistication with their classic tortoiseshell pattern. crafted from premium acetate, these frames feature subtle gold detailing. perfect for elevating any casual or refined ensemble': 'ロエベのサングラスです。クラシックなべっ甲柄で、上質なアセテート素材にさりげないゴールドディテールをあしらっています。',
    "the maison margiela box bag medium represents architectural precision in luxury handbag design. featuring the brand's signature minimalist aesthetic, this structured tote combines functionality with avant-garde style. crafted to elevate any ensemble, it embodies maison margiela's commitment to innovative design": 'メゾン マルジェラのBox Bag Mediumです。ブランドならではのミニマルな美意識を体現する構築感のあるトートバッグで、機能性とアバンギャルドなスタイルを融合しています。',
    'the maison margiela flats showcase exceptional craftsmanship in premium calf leather construction. featuring the signature love to death cut design, these sophisticated lace-up flats elevate any ensemble. perfect for the discerning fashion enthusiast seeking timeless elegance': 'メゾン マルジェラのフラットシューズです。上質なカーフレザー素材にシグネチャーのLove To Death Cutデザインを施したレースアップシューズです。',
    "the maison margiela socks bring quiet luxury to an everyday essential. featuring a split-toe silhouette and knee-length cut, this piece is crafted from a soft wool-blend fabric. designed to elevate a basic wardrobe staple, it reflects the house's signature deconstructed approach": 'メゾン マルジェラのソックスです。スプリットトゥシルエットと膝丈カットが特徴で、柔らかなウールブレンド素材で仕立てています。',
    "the rick owens firebanks skirt epitomizes avant-garde minimalism with utilitarian functionality. crafted from premium cotton, this statement piece features the designer's signature architectural approach. perfect for those seeking sophisticated edge in their wardrobe": 'リック オウエンスのFirebanksスカートです。上質なコットン素材で、デザイナーならではのアーキテクチュラルなアプローチを体現する存在感のある一枚です。',
    'the rick owens knit t-shirt': 'リック オウエンスのニットTシャツです。',
    'the rick owens pantaloni': 'リック オウエンスのパンツです。',
    "the rick owens trunk charm necklace redefines minimalist jewelry with sculptural edge. crafted from 100% brass, this piece embodies the designer's signature avant-garde aesthetic. perfect for those seeking a statement accessory with understated power": 'リック オウエンスのTrunk Charmネックレスです。100%真鍮素材で、デザイナーならではのアバンギャルドな美意識を体現する彫刻的な個性が特徴です。',
    'the rick owens leather shoes': 'リック オウエンスのレザーシューズです。',
    "the rick owens mid calf socks represent the perfect fusion of comfort and avant-garde design. crafted from a premium cotton blend featuring 60% cotton for breathability and softness. these luxury socks showcase rick owens' distinctive aesthetic through ribbed detailing and signature branding": 'リック オウエンスのMid Calf Socksです。上質なコットン60%を含むブレンド素材で通気性と柔らかさを実現。リブディテールとブランドロゴがデザイナーならではの個性を表現しています。',
    "the stone island crew neck sweater joins the brand's celebrated line of stone island sweaters. crafted from a luxurious 85% cotton and 15% cashmere blend, it offers a refined knit designed to feel effortless. featuring a subtle sleeve patch and ribbed detailing, this piece embodies understated italian craftsmanship": 'ストーンアイランドのクルーネックセーターです。上質なコットン85%・カシミヤ15%のブレンド素材で洗練されたニットに仕立て、袖にさりげないパッチをあしらっています。',
    "the stone island polo brings understated italian craftsmanship to your everyday wardrobe. crafted from a soft cotton-elastane blend, this polo is designed to move with you. featuring the brand's signature logo patch, it delivers effortless style for warmer days": 'ストーンアイランドのポロシャツです。柔らかなコットン・エラスタンブレンド素材で、ブランドを象徴するロゴパッチをあしらっています。',
    "the stone island sweaters collection welcomes this ls polo, crafted from 100% virgin wool for a refined, textured feel. featuring a classic silhouette with a buttoned placket and collared design, it brings understated sophistication to any wardrobe. designed to transition effortlessly from day to evening, this piece embodies the brand's signature blend of function and modern style": 'ストーンアイランドの長袖ポロです。100%バージンウール素材で洗練されたテクスチャー感を実現。クラシックなシルエットにボタン付き前立てと襟デザインを施しています。',
    "the stone island t-shirts collection continues with this ss t-shirt, a wardrobe essential crafted from 100% cotton. featuring the brand's signature logo patch on the chest, it embodies understated italian craftsmanship. designed to deliver everyday comfort, this piece bridges casual ease with subtle sophistication": 'ストーンアイランドの半袖Tシャツです。100%コットン素材のベーシックアイテムで、胸元にブランドを象徴するロゴパッチをあしらっています。',
    "the stone island zip-ups hoodie sweater brings understated italian craftsmanship to everyday layering. crafted from soft cotton jersey, this piece is designed to deliver comfort without sacrificing style. featuring the brand's iconic logo patch, it instantly elevates a casual wardrobe": 'ストーンアイランドのジップアップフーディーです。柔らかなコットンジャージー素材で、ブランドを象徴するロゴパッチをあしらっています。',
    'these balenciaga sweatpants redefine luxury streetwear with their relaxed silhouette. crafted from premium materials, they feature subtle logo embroidery. perfect for elevated casual styling': 'バレンシアガのスウェットパンツです。リラックスしたシルエットで、上質な素材にさりげないロゴ刺繍をあしらっています。',
    "these maison margiela boots showcase the house's iconic tabi split-toe design in premium leather construction. featuring glossy black leather and elastic side panels, these chelsea boots blend traditional craftsmanship with avant-garde aesthetics. perfect for the modern fashion enthusiast seeking distinctive luxury footwear": 'メゾン マルジェラのチェルシーブーツです。ブランドを象徴するTabiの割れたつま先デザインを上質なレザー素材で仕立て、グロッシーなブラックとゴム仕立てのサイドパネルが特徴です。',
    "these maison margiela low top sneakers epitomize understated luxury footwear. crafted from premium calf leather, they feature the brand's signature minimalist aesthetic. perfect for elevating casual ensembles with sophisticated edge": 'メゾン マルジェラのローカットスニーカーです。上質なカーフレザー素材で、ブランドならではのミニマルな美意識を体現しています。',
    "these rick owens shorts showcase the designer's signature minimalist aesthetic. crafted from premium 100% nylon, they feature a contemporary silhouette. perfect for the modern wardrobe seeking understated luxury": 'リック オウエンスのショーツです。上質な100%ナイロン素材で、デザイナーならではのミニマルな美意識を体現しています。',
    "this loewe jackets piece redefines refined outerwear with sculptural precision. crafted from a luxurious viscose wool blend, it features a fully lined silhouette. designed to elevate any wardrobe, it embodies the house's signature elegance": 'ロエベのジャケットです。上質なビスコース・ウールブレンド素材で、裏地付きのシルエットに仕立てています。',
    "this loewe shirt brings a bold, artistic edge to the brand's celebrated shirts collection. crafted from 100% cotton, it features vibrant vertical stripes in green, blue, and red. designed with an oversized fit, this piece is perfect for those who love statement dressing": 'ロエベのシャツです。100%コットン素材にグリーン・ブルー・レッドの鮮やかな縦ストライプをあしらい、オーバーサイズフィットに仕立てています。',
    'this stone island knitwear cardigan brings elevated craftsmanship to cold-weather layering. featuring a high collar and a button-down front, it delivers both warmth and refined style. crafted from a virgin wool and polyamide blend, it offers the durability stone island is known for': 'ストーンアイランドのカーディガンです。ハイカラーとボタンダウンフロントで暖かさと洗練されたスタイルを両立。バージンウール・ポリアミドブレンド素材です。',
    "this stone island sweater brings understated luxury to your cold-weather wardrobe. crafted from 100% virgin wool, it features a sleek turtleneck silhouette designed to keep you warm without sacrificing style. perfect for layering, this piece embodies the brand's signature blend of technical craftsmanship and minimalist design": 'ストーンアイランドのセーターです。100%バージンウール素材で、スリークなタートルネックシルエットが寒い季節も暖かくスタイリッシュに過ごせます。',
    "this stone island sweatshirts style embodies the brand's understated approach to luxury sportswear. crafted from pure cotton, it delivers everyday comfort without sacrificing refinement. featuring the label's signature patch logo, it instantly signals authentic craftsmanship and heritage design": 'ストーンアイランドのスウェットシャツです。ピュアコットン素材で日常の快適さを実現し、ブランドを象徴するパッチロゴをあしらっています。',
    'this stone island knitwear crew neck brings understated luxury to your everyday wardrobe. crafted from pure virgin wool, it delivers warmth without sacrificing softness. designed to complement both casual and elevated looks, this piece is a versatile cold-weather essential': 'ストーンアイランドのクルーネックニットです。ピュアバージンウール素材で、柔らかさを保ちながら暖かさを実現しています。',
    'this elegant loewe knitwear piece features premium wool construction. crafted from 99% wool with elastane for comfort. perfect for sophisticated layering throughout the seasons': 'ロエベのエレガントなニットウェアです。上質なウール素材にエラスタンを配合し、快適な着心地を実現しています。',
})


_ENGLISH_BULLET_TRANSLATIONS.update({
    # ln-cc.com: a minority of products (all confirmed Jil Sander SKUs)
    # lack Japanese localization on the site itself and fall back to raw
    # English source text for the leading (first) description sentence.
    'crewneck t-shirt in cotton jersey': 'コットンジャージー素材のクルーネックTシャツです。',
    'crewneck t-shirt in cotton jersey with straight hem': 'コットンジャージー素材のクルーネックTシャツで、ストレートヘムが特徴です。',
    'compact wallet with zip-around closure and embossed logo': 'ラウンドジップ開閉とエンボスロゴをあしらったコンパクトウォレットです。',
    'compact wallet in smooth leather with zip fastening': 'スムースレザー素材のジップ開閉のコンパクトウォレットです。',
    'technical blend fabrication in a lightweight weave': '軽やかな織りのテクニカルブレンド素材です。',
    'wool in a jersey melange weavefront half-zip fastening': 'ウールのジャージーメランジ素材で、フロントにハーフジップ開閉を施しています。',
    'low-top sneakers in smooth leather upper': 'スムースレザーアッパーのローカットスニーカーです。',
    'shoulder bag with twisted strap in leather construction': 'レザー素材のショルダーバッグで、ツイストストラップが特徴です。',
    'ballet flats in smooth leather construction': 'スムースレザー素材のバレエフラットです。',
    'strappy sandals with buckle fastening and low heel': 'バックル留めのストラップサンダルで、ローヒールが特徴です。',
    'leather wedge heels with almond toe and low heel': 'アーモンドトゥとローヒールが特徴のレザーウェッジヒールです。',
    'leather loafers in brushed finish': 'ブラッシュド仕上げのレザーローファーです。',
    'button-down shirt in striped wool weave': 'ストライプ織りのウール素材のボタンダウンシャツです。',
    'single-breasted coat with button fastening in wool construction': 'ウール素材のシングルブレストコートで、ボタン留めが特徴です。',
    'wool scarf with fringed edges and logo detail': 'フリンジのフチ取りとロゴディテールが特徴のウールスカーフです。',
    'small leather bag with woven texture and chain strap': '編み込みの質感とチェーンストラップが特徴のレザーバッグです。',
    'technical blend fabrication in a jersey weave': 'ジャージー織りのテクニカルブレンド素材です。',
    'frame handbag with alligator-embossed leather exterior': 'アリゲーター型押しレザー素材のフレームハンドバッグです。',
    'woven tote bag with structured handles and logo detail': '構築感のあるハンドルとロゴディテールが特徴の編み込みトートバッグです。',
    'detachable top handle': '取り外し可能なトップハンドル',
    'shoulder bag in croc-embossed leather with metal accents': 'クロコ型押しレザー素材のショルダーバッグで、メタルアクセントが特徴です。',
    'sleeveless blouse with draped front and asymmetric button placket': 'ドレープフロントとアシンメトリーなボタン前立てが特徴のノースリーブブラウスです。',
})

# Longest-phrase-first so e.g. "midnight blue" matches before the bare
# "blue" fallback; applied to "Color:"/"Colour:" line values only, since
# those are short, loosely-structured tokens where per-word substitution
# doesn't create the broken-grammar risk that free prose does.
_ENGLISH_COLOR_PHRASES = (
    ("midnight blue", "ミッドナイトブルー"), ("ice blue", "アイスブルー"), ("sky blue", "スカイブルー"),
    ("light blue", "ライトブルー"), ("navy blue", "ネイビー"), ("blue grey", "ブルーグレー"),
    ("taupe beige", "トープベージュ"), ("dark navy", "ダークネイビー"), ("dark brown", "ダークブラウン"),
    ("dark taupe", "ダークトープ"),
    ("vintage effect", "ヴィンテージ加工"), ("stone wash", "ストーンウォッシュ"),
    ("black", "ブラック"), ("white", "ホワイト"), ("grey", "グレー"), ("gray", "グレー"),
    ("navy", "ネイビー"), ("blue", "ブルー"), ("red", "レッド"), ("green", "グリーン"),
    ("brown", "ブラウン"), ("beige", "ベージュ"), ("taupe", "トープ"), ("cream", "クリーム"),
    ("ivory", "アイボリー"), ("burgundy", "バーガンディ"), ("bordeaux", "ボルドー"),
    ("pink", "ピンク"), ("purple", "パープル"), ("yellow", "イエロー"), ("orange", "オレンジ"),
    ("khaki", "カーキ"), ("olive", "オリーブ"), ("gold", "ゴールド"), ("silver", "シルバー"),
    ("multicolor", "マルチカラー"), ("multicolour", "マルチカラー"), ("mocha", "モカ"),
    ("sand", "サンド"), ("stone", "ストーン"), ("tannin", "タンニン"), ("espresso", "エスプレッソ"),
)


def _translate_english_color_text(text: str) -> str:
    result = text
    for phrase, translation in _ENGLISH_COLOR_PHRASES:
        result = re.sub(re.escape(phrase), translation, result, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", result).strip(" /")


# labelsfashion.com's scraped "Materials:" line (see _materials_from_html()
# in shops/labelsfashion.py) is a "{Part}: {N}% {Material}[, {N}% {Material}
# ...]" breakdown — e.g. "Padding: 80% Duck Down, 20% Feather" — that varies
# per product, so it's translated word-by-word here rather than via the
# exact-match _ENGLISH_BULLET_TRANSLATIONS dictionary. This is the down/
# feather composition a buyer flagged as legally required for down items
# under Japan's 家庭用品品質表示法 (Household Goods Quality Labeling Act),
# but the same pattern also covers ordinary shell/lining fabric breakdowns.
_MATERIAL_WORD_TRANSLATIONS = {
    "DUCK DOWN": "ダックダウン", "GOOSE DOWN": "グースダウン", "FEATHER": "フェザー",
    "DOWN": "ダウン", "POLYAMIDE": "ポリアミド", "POLYESTER": "ポリエステル",
    "COTTON": "コットン", "VIRGIN WOOL": "バージンウール", "WOOL": "ウール",
    "ELASTANE": "エラスタン", "POLYURETHANE": "ポリウレタン", "NYLON": "ナイロン",
    "VISCOSE": "ビスコース", "LAMB LEATHER": "ラムレザー", "LEATHER": "レザー",
    "SILK": "シルク", "CASHMERE": "カシミヤ", "LINEN": "リネン",
    "ACETATE": "アセテート", "SPANDEX": "スパンデックス", "RAYON": "レーヨン",
    "ACRYLIC": "アクリル", "CUPRO": "キュプラ", "MOHAIR": "モヘア", "ALPACA": "アルパカ",
}
_MATERIAL_PART_TRANSLATIONS = {
    "PADDING": "中綿", "HOOD LINING": "フードの裏地", "LINING": "裏地",
    "BODY": "本体", "COATING": "コーティング", "SHELL": "表地", "OUTER": "表地",
    "INNER": "裏地", "TRIM": "トリム", "CUFFS": "袖口", "COLLAR": "襟",
}
_MATERIAL_LINE_PATTERN = re.compile(
    r"^(?:(?P<part>[A-Za-z][A-Za-z /]*?):\s*)?"
    r"(?P<body>\d{1,3}%\s*[A-Za-z][A-Za-z /-]*(?:,\s*\d{1,3}%\s*[A-Za-z][A-Za-z /-]*)*)$"
)


def _translate_materials_line(stripped: str) -> str | None:
    match = _MATERIAL_LINE_PATTERN.match(stripped)
    if not match:
        return None
    translated_pieces = []
    for piece in match.group("body").split(","):
        piece_match = re.match(r"^(\d{1,3}%)\s*(.+)$", piece.strip())
        if not piece_match:
            return None
        percentage, material = piece_match.group(1), piece_match.group(2).strip().upper()
        material_jp = _MATERIAL_WORD_TRANSLATIONS.get(material)
        if material_jp is None:
            return None
        translated_pieces.append(f"{material_jp}{percentage}")
    body_jp = "・".join(translated_pieces)
    part = match.group("part")
    part_jp = _MATERIAL_PART_TRANSLATIONS.get(part.strip().upper(), part.strip()) if part else "素材"
    return f"{part_jp}：{body_jp}"


# Generic material/boilerplate words and phrases with one standard
# translation, applied per-line as _translate_english_bullet_line()'s last
# fallback rather than as a whole-text substitution before dictionary
# lookup (as this used to be structured). That ordering was a real bug:
# substituting "Cotton" -> "コットン" across the whole description *before*
# splitting into lines and checking _ENGLISH_BULLET_TRANSLATIONS meant any
# leading sentence or bullet containing one of these words (e.g. "The
# Maison Margiela Folded Collar Cotton Shirt represents...") no longer
# matched its dictionary entry exactly, silently leaving most of the
# sentence in English even though a translation existed for it (confirmed
# live: a buyer reported "翻訳できてない" for exactly this case). Now the
# per-line dictionary lookup runs first, against the untouched original
# text, and these generic replacements only fire on whatever's left over.
_GENERIC_MATERIAL_WORD_REPLACEMENTS = {
    "MADE IN Italy": "イタリア製", "MADE IN Turkey": "トルコ製", "Cotton": "コットン",
    "COTTON": "コットン", "POLYAMIDE": "ポリアミド", "ELASTANE": "エラスタン",
    "VIRGIN WOOL": "バージンウール", "WOOL": "ウール", "LAMB LEATHER": "ラムレザー",
    "Silk": "シルク", "Cupro": "キュプラ",
}


def _apply_generic_word_replacements(line: str) -> str:
    for source, replacement in _GENERIC_MATERIAL_WORD_REPLACEMENTS.items():
        line = line.replace(source, replacement)
    line = re.sub(
        r"LA MODELLA [ÈE] ALTA\s+(\d+)\s*CM E INDOSSA LA TAGLIA\s+([^\s,;]+)(?:\s+IT)?",
        r"モデル身長\1cm、着用サイズ\2 IT", line, flags=re.IGNORECASE,
    )
    line = re.sub(
        r"IL MODELLO [ÈE] ALTO\s+(\d+)\s*CM E INDOSSA LA TAGLIA\s+([^\s,;]+)(?:\s+IT)?",
        r"モデル身長\1cm、着用サイズ\2 IT", line, flags=re.IGNORECASE,
    )
    line = re.sub(r"\bnazione\s+madeIn\b", "", line, flags=re.IGNORECASE)
    line = re.sub(r"\bTessuto Primario\b", "主素材", line, flags=re.IGNORECASE)
    line = re.sub(r"\bTessuto Secondario\b", "副素材", line, flags=re.IGNORECASE)
    return line


def _translate_english_bullet_line(line: str, *, allow_partial_word_swap: bool = True) -> str:
    marker = "・" if line.startswith("・") else ""
    body = line[len(marker):] if marker else line
    stripped = body.strip().rstrip(".")
    color_match = re.match(r"^(colou?r)\s*:\s*(.+)$", stripped, flags=re.IGNORECASE)
    if color_match:
        return f"{marker}カラー：{_translate_english_color_text(color_match.group(2))}"
    materials_translation = _translate_materials_line(stripped)
    if materials_translation:
        return f"{marker}{materials_translation}"
    translation = _ENGLISH_BULLET_TRANSLATIONS.get(stripped.lower())
    if translation:
        return f"{marker}{translation}"
    # A bullet line is short and self-contained, so swapping a bare material
    # word in place (via _apply_generic_word_replacements) still reads fine
    # even when the rest of the line stays English. The free-form lead
    # sentence is different: it's the line the caller drops entirely when it
    # comes back with no Japanese in it at all (since _description()'s own
    # header already restates the brand/product type) — but a bare in-place
    # word swap there defeats that check by leaving behind a stray Japanese
    # word in an otherwise still-English sentence (confirmed live: "Tech
    # Wool Silk Coat" became "Tech Wool シルク Coat", a broken half-English/
    # half-Japanese fragment that no longer reads as untranslated and so was
    # never dropped). Disabled there; the whole sentence is left in English
    # instead, which the caller already treats as an acceptable fallback.
    if not allow_partial_word_swap:
        return marker + body
    return marker + _apply_generic_word_replacements(body)


def _positive_int(row: dict[str, str], key: str) -> int:
    try:
        value = int(Decimal(row[key]))
    except (KeyError, InvalidOperation, ValueError) as error:
        raise CandidatePreparationError(f"Candidate has invalid {key}: {row.get(key, '')}") from error
    if value <= 0:
        raise CandidatePreparationError(f"Candidate has non-positive {key}: {value}")
    return value


def _decimal(row: dict[str, str], key: str) -> Decimal:
    raw = row.get(key, "").strip().removesuffix("%")
    try:
        value = Decimal(raw)
    except InvalidOperation as error:
        raise CandidatePreparationError(f"Candidate has invalid {key}: {row.get(key, '')}") from error
    return value / 100 if row.get(key, "").strip().endswith("%") else value
