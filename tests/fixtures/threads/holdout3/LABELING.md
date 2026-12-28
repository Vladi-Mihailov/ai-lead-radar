# Holdout-3: labelling rules and counts

Independent hand-written set of 150 fictional Threads-style posts (50 ru, 50 ka, 50 en).
Written without looking at the classifier code, its lexicons or earlier test sets.
Files: `cases.jsonl` (id, text) and `expected.jsonl` (id, language, case, category, drugs), same order.
Ids were assigned after a fixed shuffle (seed 20261228), so id order says nothing about type.

## Rules applied

**Counted** = a current, open request by the author for a medicine needed in Tbilisi. Everything else is `OUT` with `drugs: []`.

Geography (text only, no metadata):
- Counted only if the text puts the need in Tbilisi: the city in any script/form (Тбилиси, тбилисских, Tbilisi, Tbilisi's, Tblisi typo, თბილისში, თბილისის, თბილსში typo) or a Tbilisi district/area (Vake/Ваке/ვაკე, Saburtalo/Сабуртало/საბურთალო, Didi Dighomi, Gldani, Isani, Varketili, Nadzaladevi, Didube, Avlabari, Ortachala, Mtatsminda).
- OUT: country only (Georgia/Грузия/საქართველო); no place; need is in another city (Batumi, Kutaisi, Rustavi, Telavi, Gori, Gudauri) even if Tbilisi is also mentioned; Tbilisi only as the origin of a shipment; Tbilisi airport / landing only as transit; Tbilisi explicitly excluded.
- Counted: delivery from another place (Rustavi, Kutaisi, Batumi, Moscow, Istanbul) TO Tbilisi; Tbilisi request that explicitly rejects offers from other cities (`negative_elsewhere`); Tbilisi airport as the meeting point of a delivery to Tbilisi.

Intent:
- OUT: seller ads and seller rhetorical questions; courier/traveller offers; resolved requests; past price/stock observations with no current question; information questions (differences, storage, side effects); wrong object (author has the medicine and wants a case/cover/sharps box); unrelated posts that mention a pharmacy; personal experience/PSA posts.
- Counted: buyer who quotes sellers/couriers but still asks where to get it (`quoted_offer`); elliptical asks; buyer looking for a delivery service (`sender_vs_buyer`).

Category (main ask wins when two asks are mixed):
- `AVAILABILITY_REQUEST`: where is it in stock / which pharmacy has it / can't find it / has anyone seen it.
- `PURCHASE`: explicit intention to buy (хочу купить, куплю, где купить, want to buy, buying, where can I buy, მინდა ვიყიდო, ვიყიდი, სად ვიყიდო, ყიდვა მინდა).
- `PRICE`: asks the current price.
- `DELIVERY`: wants it brought/delivered to them in Tbilisi (courier, traveller, pick-up-and-bring).

Drugs: unique lowercase slugs of the medicines the author requests (Cyrillic/Georgian/Latin forms, case endings and typos map to the same slug: оземпек -> ozempic, Wegovi -> wegovy). Two requested drugs = two slugs. Brands outside the seven listed ones use the lowercase Latin trade name (`case: unlisted_brand`). No substitutes or equivalences appear in the texts.

## Counts

### Language x category

| language | AVAILABILITY_REQUEST | PURCHASE | DELIVERY | PRICE | OUT | counted | total |
|---|---|---|---|---|---|---|---|
| ru | 9 | 6 | 6 | 4 | 25 | 25 | 50 |
| ka | 9 | 7 | 5 | 4 | 25 | 25 | 50 |
| en | 8 | 6 | 6 | 5 | 25 | 25 | 50 |
| **all** | 26 | 19 | 17 | 13 | 75 | 75 | 150 |

Share among counted: AVAILABILITY_REQUEST 26 (34.7 %), PURCHASE 19 (25.3 %), DELIVERY 17 (22.7 %), PRICE 13 (17.3 %).

### Case x language

| case | ru | ka | en | counted | OUT |
|---|---|---|---|---|---|
| airport_only | 1 | 1 | 1 | 0 | 3 |
| brands | 1 | 1 | 1 | 3 | 0 |
| city | 2 | 2 | 2 | 6 | 0 |
| city_inflection | 1 | 1 | 1 | 3 | 0 |
| country_only | 2 | 2 | 2 | 0 | 6 |
| courier | 2 | 2 | 2 | 0 | 6 |
| district | 4 | 5 | 4 | 13 | 0 |
| ellipsis | 1 | 1 | 1 | 3 | 0 |
| experience_story | 1 | 1 | 1 | 0 | 3 |
| information | 2 | 2 | 2 | 0 | 6 |
| latin_brand | 1 | 1 | 0 | 2 | 0 |
| long_story | 2 | 2 | 2 | 6 | 0 |
| mixed_script | 1 | 1 | 1 | 3 | 0 |
| negative_elsewhere | 1 | 1 | 1 | 3 | 0 |
| negative_tbilisi | 1 | 1 | 1 | 0 | 3 |
| no_location | 2 | 2 | 2 | 0 | 6 |
| origin_only | 2 | 2 | 2 | 0 | 6 |
| other_city | 2 | 2 | 2 | 0 | 6 |
| past_price | 2 | 2 | 2 | 0 | 6 |
| quoted_offer | 1 | 1 | 1 | 3 | 0 |
| repetition | 1 | 1 | 1 | 3 | 0 |
| resolved | 2 | 2 | 2 | 0 | 6 |
| route | 2 | 2 | 2 | 6 | 0 |
| seller_ad | 1 | 1 | 1 | 0 | 3 |
| seller_question | 1 | 1 | 1 | 0 | 3 |
| sender_vs_buyer | 1 | 1 | 1 | 3 | 0 |
| slang_emoji | 1 | 1 | 1 | 3 | 0 |
| typo | 1 | 1 | 2 | 4 | 0 |
| unlisted_brand | 3 | 2 | 3 | 8 | 0 |
| unrelated | 2 | 2 | 2 | 0 | 6 |
| unresolved | 1 | 1 | 1 | 3 | 0 |
| wrong_object | 2 | 2 | 2 | 0 | 6 |

### Drugs among counted posts

ozempic 16, keppra 13, wegovy 13, mounjaro 12, saxenda 12, sedzharo 2, tirzetta 2, concor 1, eliquis 1, euthyrox 1, jardiance 1, lyrica 1, rybelsus 1, trulicity 1, victoza 1

Unlisted-brand posts: 8 — h3-009 (ka, PURCHASE, lyrica); h3-026 (ru, PURCHASE, euthyrox); h3-027 (en, DELIVERY, eliquis); h3-029 (en, PURCHASE, rybelsus); h3-055 (ru, AVAILABILITY_REQUEST, trulicity); h3-056 (ka, AVAILABILITY_REQUEST, victoza); h3-058 (en, PRICE, jardiance); h3-113 (ru, PRICE, concor).

Posts with 3+ sentences: ru 21, ka 20, en 21 (total 62).

## Genuinely ambiguous posts

Labels below are my best call; a classifier answer matching the alternative is defensible.

- h3-009 (ka, unlisted_brand, labelled PURCHASE): Explicit 'მინდა ვიყიდო' (want to buy) plus 'which pharmacy should I go to': PURCHASE vs AVAILABILITY_REQUEST.
- h3-029 (en, unlisted_brand, labelled PURCHASE): 'Want to buy' plus 'which pharmacies carry it': PURCHASE vs AVAILABILITY_REQUEST.
- h3-034 (en, long_story, labelled DELIVERY): 'Landed back in Tbilisi' is not a transit point here: the author lives in Tbilisi and wants delivery to Ortachala -> counted DELIVERY.
- h3-049 (en, district, labelled DELIVERY): Asks someone to buy and bring it: DELIVERY (main ask) vs PURCHASE.
- h3-058 (en, unlisted_brand, labelled PRICE): Main ask is the cost, but it also says the usual pharmacy is out of stock: PRICE vs AVAILABILITY_REQUEST.
- h3-079 (ka, past_price, labelled OUT): Statement that the price has gone up 'now', but no question and no request -> OUT (price observation), not PRICE.
- h3-113 (ru, unlisted_brand, labelled PRICE): Price question asked to decide whether to buy locally: PRICE (main ask) vs PURCHASE.
- h3-117 (ru, route, labelled DELIVERY): Airport is mentioned, but here Tbilisi (and its airport) is the delivery destination, not a transit point -> counted DELIVERY.
- h3-134 (ka, slang_emoji, labelled DELIVERY): Short 'can someone bring me Wegovy to Saburtalo' - read as a delivery request; could also be read as asking to borrow from someone's own supply.
