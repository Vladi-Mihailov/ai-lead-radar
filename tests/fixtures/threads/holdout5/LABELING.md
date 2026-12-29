# Holdout 5: labeling notes

150 hand-written, fictional Threads-style posts about looking for medicines in Georgia:
50 Russian, 50 Georgian, 50 English. No real people, usernames, phone numbers, links or
diagnoses of real people. The set was written without looking at the classifier, its
configs, lexicons, tests or earlier evaluation sets.

Files:
- `cases.jsonl`: `{"id", "text"}`, one post per line.
- `expected.jsonl`: `{"id", "language", "case", "category", "drugs"}`, same ids, same order.
- Generator with self-checks: `..\holdout5_tools\gen_holdout5.py`.

Order was shuffled with `random.Random(20261229).shuffle(...)` before ids h5-001..h5-150
were assigned, so id order says nothing about language, category or case.

## Counted vs OUT

A post is **counted** only if it is a current, open request by the author for a medicine
needed in Tbilisi. Everything else is `OUT` with `drugs: []`.

Requests made on behalf of a family member ("for my mum", "asking for my aunt") are still the
author's request. A partly resolved request whose author says the need is still open is counted.

### Categories for counted posts

- `AVAILABILITY_REQUEST`: where is it in stock, which pharmacy has it, can't find it, has anyone seen it.
- `PURCHASE`: explicit intention to buy (хочу купить, куплю, где купить, want to buy, buying,
  where can I buy, მინდა ვიყიდო, ვიყიდი, სად ვიყიდო).
- `PRICE`: asks the current price.
- `DELIVERY`: wants it brought or delivered to them in Tbilisi (courier, traveller,
  pick-up-and-bring, pharmacy home delivery).

When two asks are mixed, the main ask wins. Tie rules I applied:
- An explicit buy verb as the stated goal beats a trailing "which pharmacy has it" -> `PURCHASE`.
- "Is there a pharmacy that delivers / brings it" is `DELIVERY`, not availability.
- A traveller asked to carry it TO Tbilisi is `DELIVERY`, even if the post also says
  it cannot be found locally.

### Geography (from the text only)

Counted only if the text puts the need in Tbilisi: any script or inflected form
(Тбилиси, тбилисских, Tbilisi's, თბილისში, თბილისის, tbilisshi), common typos
(тбилсии, Tiblisi, Tblisi, თბილსში, თბლისში) or a Tbilisi district (Vake, Saburtalo,
Gldani, Isani, Varketili, Didube, Nadzaladevi, Avlabari, Ortachala, Mtatsminda,
Didi Dighomi, Vazisubani, Sololaki, in any script). A district alone is enough.

OUT: country only (Georgia); no place at all; need in another city (Batumi, Kutaisi,
Rustavi, Telavi, Gori, Zugdidi, Poti, or abroad) even if Tbilisi is also mentioned;
Tbilisi only as the origin of a shipment; Tbilisi airport only as transit; Tbilisi
explicitly excluded.

Counted: delivery from elsewhere TO Tbilisi; a Tbilisi request that rejects offers from
other cities; author currently abroad while the need is in Tbilisi. Note that
"Rustaveli Avenue" is a Tbilisi street, not the city of Rustavi.

### Intent OUT

Seller ads and seller rhetorical questions ("Can't find X? We have it"); courier or traveller
offers; resolved requests; past price or stock observations with no current question;
information questions (storage, side effects, customs, legality); wrong object (author has the
medicine and wants a cooler, case, pill box, sharps box or needles); unrelated posts that
mention a pharmacy (roommates, jobs, lost pet); personal experience posts; news; reposted
offers or giveaways.

### Drugs

Unique lowercase slugs of the medicines the author requests, one slug per requested medicine
(two medicines = two slugs). Listed slugs: tirzetta, sedzharo, ozempic, wegovy, keppra,
mounjaro, saxenda, written in the texts in any script, case or typo form (Вигови, мунжаро,
ოზემპიკს, Saxenda, sedzharo...). A medicine that is mentioned but explicitly not needed is
not listed. Exactly 8 counted posts request a brand outside the list; they carry the lowercase
Latin trade name and case `unlisted_brand`: h5-029 (humira), h5-040 (lantus), h5-064 (clexane), h5-066 (duphaston), h5-098 (keppra+depakine), h5-125 (tegretol), h5-132 (crestor), h5-136 (symbicort).
Two-drug posts: h5-027 (ozempic+keppra), h5-098 (keppra+depakine), h5-106 (wegovy+keppra), h5-139 (saxenda+keppra).
No post states or implies that one medicine substitutes another.

### Case field

For counted posts, `case` names the main surface variation (city, typo, district, slang...).
For OUT posts, `case` names the main reason the post is OUT (seller_ad, other_city...).
`route` and `quoted_offer` appear on both sides: route TO Tbilisi or a rejected quoted offer is
counted; route FROM Tbilisi or a reposted offer is OUT. Case types added beyond the suggested
list: `formal` (polite formal request), `dm_buyer` (buyer asking for DMs), `no_place`
(request with no place at all).

## Counts

### Language x category

| language | AVAILABILITY_REQUEST | PURCHASE | PRICE | DELIVERY | OUT | counted | total |
|---|---|---|---|---|---|---|---|
| ru | 9 | 6 | 5 | 5 | 25 | 25 | 50 |
| ka | 9 | 6 | 5 | 5 | 25 | 25 | 50 |
| en | 9 | 6 | 5 | 5 | 25 | 25 | 50 |
| **all** | 27 | 18 | 15 | 15 | 75 | 75 | 150 |

Counted mix overall: AVAILABILITY 27 (36%), PURCHASE 18 (24%), DELIVERY 15 (20%), PRICE 15 (20%).

### Case type

| case | counted | OUT | ru | ka | en | total |
|---|---|---|---|---|---|---|
| information | 0 | 9 | 3 | 3 | 3 | 9 |
| district | 8 | 0 | 3 | 3 | 2 | 8 |
| long_story | 8 | 0 | 3 | 3 | 2 | 8 |
| seller_ad | 0 | 8 | 3 | 3 | 2 | 8 |
| unlisted_brand | 8 | 0 | 3 | 2 | 3 | 8 |
| other_city | 0 | 7 | 2 | 3 | 2 | 7 |
| unrelated | 0 | 7 | 2 | 2 | 3 | 7 |
| city | 6 | 0 | 2 | 2 | 2 | 6 |
| courier | 0 | 6 | 2 | 2 | 2 | 6 |
| route | 3 | 3 | 2 | 2 | 2 | 6 |
| slang_emoji | 6 | 0 | 2 | 2 | 2 | 6 |
| typo | 6 | 0 | 2 | 2 | 2 | 6 |
| wrong_object | 0 | 6 | 2 | 2 | 2 | 6 |
| negative_elsewhere | 5 | 0 | 1 | 2 | 2 | 5 |
| quoted_offer | 2 | 3 | 2 | 1 | 2 | 5 |
| ellipsis | 4 | 0 | 1 | 1 | 2 | 4 |
| experience | 0 | 4 | 1 | 1 | 2 | 4 |
| resolved | 0 | 4 | 2 | 1 | 1 | 4 |
| airport_only | 0 | 3 | 1 | 1 | 1 | 3 |
| brands | 3 | 0 | 1 | 1 | 1 | 3 |
| city_inflection | 3 | 0 | 1 | 1 | 1 | 3 |
| country_only | 0 | 3 | 1 | 1 | 1 | 3 |
| mixed_script | 3 | 0 | 1 | 1 | 1 | 3 |
| negative_tbilisi | 0 | 3 | 1 | 1 | 1 | 3 |
| news | 0 | 3 | 1 | 1 | 1 | 3 |
| no_place | 0 | 3 | 1 | 1 | 1 | 3 |
| past_price | 0 | 3 | 1 | 1 | 1 | 3 |
| repetition | 3 | 0 | 1 | 1 | 1 | 3 |
| translit | 3 | 0 | 1 | 2 | 0 | 3 |
| formal | 2 | 0 | 0 | 1 | 1 | 2 |
| dm_buyer | 1 | 0 | 0 | 0 | 1 | 1 |
| latin_brand | 1 | 0 | 1 | 0 | 0 | 1 |

### Requested drugs (counted posts only)

| slug | listed | ru | ka | en | total |
|---|---|---|---|---|---|
| keppra | yes | 5 | 4 | 4 | 13 |
| mounjaro | yes | 4 | 4 | 4 | 12 |
| ozempic | yes | 3 | 4 | 4 | 11 |
| wegovy | yes | 3 | 3 | 4 | 10 |
| saxenda | yes | 3 | 3 | 3 | 9 |
| sedzharo | yes | 3 | 3 | 2 | 8 |
| tirzetta | yes | 3 | 3 | 2 | 8 |
| clexane | no | 1 | 0 | 0 | 1 |
| crestor | no | 0 | 0 | 1 | 1 |
| depakine | no | 1 | 0 | 0 | 1 |
| duphaston | no | 1 | 0 | 0 | 1 |
| humira | no | 0 | 0 | 1 | 1 |
| lantus | no | 0 | 1 | 0 | 1 |
| symbicort | no | 0 | 1 | 0 | 1 |
| tegretol | no | 0 | 0 | 1 | 1 |

Posts longer than two sentences (generator heuristic: sentence-ending punctuation or line
break): 72 of 150.

## Ambiguous or borderline ids

- h5-003 (ru, AVAILABILITY_REQUEST, case long_story): UPD says one pack was found, but the author states the need is still open -> counted, not resolved.
- h5-027 (ka, PURCHASE, case brands): Ends with 'does anyone know such a pharmacy', but the stated goal is to buy both in one place -> PURCHASE.
- h5-029 (en, PURCHASE, case unlisted_brand): 'Want to buy' plus 'which pharmacies sell it' -> explicit buy intent is the main ask, PURCHASE over AVAILABILITY.
- h5-034 (en, OUT, case other_city): Tbilisi is the author's workplace, but the need is explicitly near home in Rustavi -> other_city OUT.
- h5-035 (ka, OUT, case courier): Kutaisi -> Tbilisi direction looks like a counted route, but it is a traveller's offer, not a request -> courier OUT.
- h5-037 (ka, AVAILABILITY_REQUEST, case long_story): Telavi is mentioned as the author's home town, but the need is now in Varketili/Tbilisi -> counted.
- h5-053 (ru, OUT, case no_place): Open, urgent request, but no place at all in the text -> OUT by the geography rule.
- h5-060 (en, DELIVERY, case route): Two cities: Kutaisi is the origin, the need is in Didube/Tbilisi -> counted DELIVERY (delivery TO Tbilisi).
- h5-063 (en, AVAILABILITY_REQUEST, case district): Ozempic is mentioned but explicitly not needed; only Keppra is requested -> drugs [keppra].
- h5-076 (ru, DELIVERY, case district): Worded as 'is there a pharmacy that...', but the thing asked for is home delivery -> DELIVERY, not AVAILABILITY.
- h5-086 (ru, DELIVERY, case route): Tbilisi airport appears only as a meeting point at the destination, not as transit; need is in Tbilisi -> counted DELIVERY.
- h5-090 (ru, DELIVERY, case long_story): Author is abroad (Almaty) but the need is in Avlabari/Tbilisi -> counted DELIVERY.
- h5-097 (ka, OUT, case wrong_object): Contains the purchase phrase 'სად ვიყიდო' + Tbilisi + Mounjaro, but the object is a cooler bag -> wrong_object OUT.
- h5-099 (ru, OUT, case route): A real delivery request, but Tbilisi is only the origin and the need is in Zugdidi -> OUT.
- h5-100 (ka, DELIVERY, case long_story): Mentions not managing to buy it ('ყიდვას'), but the actual ask is home delivery in Nadzaladevi -> DELIVERY.
- h5-116 (en, OUT, case information): Tbilisi airport is the entry point (not transit), but the ask is a customs rule -> information OUT.
- h5-120 (ka, OUT, case unrelated): Job ad that combines courier + delivery + pharmacy + Tbilisi, but no medicine request -> unrelated OUT.
- h5-123 (en, PRICE, case mixed_script): Asked on behalf of a relative ('asking for my aunt') -> still the author's open request, counted PRICE.
- h5-124 (ru, AVAILABILITY_REQUEST, case quoted_offer): Quotes a Batumi offer; the author rejects it and asks for a Tbilisi pharmacy -> counted (Tbilisi request rejecting another city).
- h5-127 (en, AVAILABILITY_REQUEST, case city): 'Rustaveli Avenue' is a Tbilisi street, not the city of Rustavi -> counted.
- h5-128 (ka, DELIVERY, case route): Batumi appears first, but only as the origin; the medicine must be brought TO Tbilisi -> counted DELIVERY.
- h5-144 (ru, OUT, case information): Moving to Tbilisi with the drug, but the only ask is a customs rule -> information OUT, no request for the medicine.
- h5-145 (ka, OUT, case quoted_offer): Quotes a Tbilisi delivery offer; the author only asks whether it is a scam -> OUT.
- h5-146 (ru, OUT, case wrong_object): Asks where to buy pen needles in Tbilisi; needles are supplies, not the medicine (author has Saxenda) -> wrong_object OUT.
- h5-149 (en, OUT, case airport_only): Tbilisi airport only as transit, need in Batumi -> OUT (also fits other_city).

## Self-checks run by the generator

- 150 records, 50 per language, 25 counted + 25 OUT per language, counted mix 9/6/5/5 per language.
- cases.jsonl and expected.jsonl written from the same shuffled list (ids aligned line by line).
- OUT posts have empty drugs; counted posts have at least one slug.
- Every listed slug of a counted post appears in its text in some form; counted posts do not
  mention other listed drugs unless marked (one case, documented above).
- Non-listed slugs only with case `unlisted_brand`; exactly 8 such posts; none of the excluded brands.
- All 150 texts distinct; no `@`, links or phone-like digit runs; UTF-8 without BOM, LF endings,
  real Cyrillic/Georgian characters.
