# Holdout-4 labelling notes

Independent set written without access to the classifier, its lexicons or earlier test sets. All 150 texts are fictional (no real people, usernames, phones, links or diagnoses). Ids were shuffled with a fixed seed (20261228), so id order says nothing about type.

Files: `cases.jsonl` (id, text) and `expected.jsonl` (id, language, case, category, drugs), same ids, same order.

## Rules applied

**Counted** = a current, open request by the author for a medicine needed in Tbilisi. Everything else is `OUT` with `drugs: []`.

Geography (text only, no metadata):
- Counted only if the text names Tbilisi (any spelling, case form, adjective, typo, Latin transliteration) or a Tbilisi district (Vake, Saburtalo, Vake-Saburtalo, Didi Dighomi, Digomi, Didube, Gldani, Isani, Varketili, Nadzaladevi, Avlabari, Ortachala, Mtatsminda, Sololaki) as the place of need.
- OUT: only the country named; no place; the need is in another city (even if Tbilisi is also mentioned); Tbilisi only as the origin of a shipment; Tbilisi airport only as a transit point; Tbilisi explicitly excluded.
- Counted: route *to* Tbilisi from another city/country (destination = Tbilisi); "in Tbilisi, no offers from Batumi/Kutaisi"; meeting at Tbilisi airport when the destination is Tbilisi.

Intent:
- OUT: seller ads and seller rhetorical questions; courier/traveller offers; courier-service ads; resolved requests (found/bought/brought, thank-you posts); past price/stock observations with no current question; information questions (differences, injection schedule, customs/carry-on rules); wrong object (author has the drug and wants a cooling case or sharps container); unrelated posts mentioning a pharmacy (flat, room-mate, cafe); news; personal experience stories.
- Counted: author quotes/rejects seller offers but asks where to get it; elliptical asks; tried-and-failed, still looking; buyer asking which courier service can deliver to them.

Category (main ask when two are present):
- `AVAILABILITY_REQUEST` - where is it in stock / which pharmacy has it / has anyone seen it.
- `PURCHASE` - explicit intention to buy (куплю / хочу купить / где купить; want/looking to buy, will buy; ვიყიდი / მინდა ვიყიდო).
- `PRICE` - asks the current price.
- `DELIVERY` - wants it brought or delivered to them in Tbilisi (traveller from abroad, from another Georgian city, courier inside the city).

Drugs: unique slugs of the medicines the author requests (listed seven: tirzetta, sedzharo, ozempic, wegovy, keppra, mounjaro, saxenda; any script, case ending, Latin brand inside Cyrillic/Georgian, translit, human typos such as Мунжаро, Wegowy, ქეპრა). Same name twice = one slug; two different requested drugs = both. Eight counted posts name a real trade name outside the list (`case = unlisted_brand`, slug = lowercase Latin trade name). No equivalences or substitutes are claimed in any text.

## Counts

Total: 150 posts, 75 counted, 75 OUT. Posts with more than 2 sentences (approx.): 57.

| language | counted | OUT | total |
|---|---|---|---|
| ru | 25 | 25 | 50 |
| ka | 25 | 25 | 50 |
| en | 25 | 25 | 50 |

| category | ru | ka | en | total | share of counted |
|---|---|---|---|---|---|
| AVAILABILITY_REQUEST | 9 | 9 | 8 | 26 | 34.7 % |
| PURCHASE | 6 | 6 | 7 | 19 | 25.3 % |
| DELIVERY | 6 | 5 | 5 | 16 | 21.3 % |
| PRICE | 4 | 5 | 5 | 14 | 18.7 % |
| OUT | 25 | 25 | 25 | 75 | - |

| case | counted | OUT |
|---|---|---|
| airport_only | 0 | 3 |
| brands | 6 | 0 |
| city | 6 | 0 |
| city_inflection | 3 | 0 |
| country_only | 0 | 6 |
| courier | 0 | 6 |
| district | 6 | 0 |
| ellipsis | 3 | 0 |
| experience | 0 | 3 |
| information | 0 | 6 |
| latin_brand | 4 | 0 |
| long_story | 6 | 0 |
| mixed_script | 2 | 0 |
| negative_elsewhere | 3 | 0 |
| negative_tbilisi | 0 | 3 |
| news | 0 | 3 |
| no_location | 0 | 6 |
| origin_only | 0 | 4 |
| other_city | 0 | 3 |
| past_price | 0 | 6 |
| quoted_offer | 3 | 0 |
| repetition | 3 | 0 |
| resolved | 0 | 7 |
| route | 6 | 0 |
| seller_ad | 0 | 5 |
| seller_question | 0 | 3 |
| sender_vs_buyer | 3 | 0 |
| slang_emoji | 3 | 0 |
| translit | 1 | 0 |
| typo | 6 | 0 |
| unlisted_brand | 8 | 0 |
| unrelated | 0 | 6 |
| unresolved | 3 | 0 |
| wrong_object | 0 | 5 |

Unlisted-brand posts (8):

- h4-012 (ru, PURCHASE, xarelto)
- h4-016 (ru, AVAILABILITY_REQUEST, euthyrox)
- h4-074 (en, DELIVERY, trulicity)
- h4-092 (ka, DELIVERY, victoza)
- h4-138 (ka, AVAILABILITY_REQUEST, concor)
- h4-139 (en, AVAILABILITY_REQUEST, lamictal)
- h4-140 (en, PURCHASE, rybelsus)
- h4-147 (ru, PRICE, lyrica)

## Genuinely ambiguous / borderline posts

Labels below are my final answer; the note says what a reasonable second reading would be.

- h4-040 - Counted PRICE; contains a past observation ('last time I checked in the summer') but asks the current price.
- h4-045 - Counted; Georgian written in Latin transliteration ('tbilisshi', 'ozempiki'); language labelled ka.
- h4-055 - Counted DELIVERY. 'Встречу в аэропорту' is the Tbilisi airport as the meeting point of a Moscow→Tbilisi route; the need is in Tbilisi (Vake also named). Not airport_only.
- h4-056 - Counted PURCHASE ('Will buy ... today'), but the actual question is 'which pharmacy' (AVAILABILITY_REQUEST is a defensible second label).
- h4-059 - OUT news: ends with a question ('Кто был — как вам?') but about a pharmacy, no drug requested.
- h4-070 - OUT resolved: author already bought it and shares where; no open request.
- h4-075 - Counted DELIVERY although another city (Kutaisi) is named: Kutaisi is the origin, Tbilisi is the destination.
- h4-086 - OUT information: customs/prescription question before a trip to Tbilisi, no request to obtain the drug.
- h4-088 - Counted PURCHASE ('ვიყიდი Ozempic-ს'), but asks where to go (AVAILABILITY_REQUEST is a defensible second label).
- h4-095 - OUT information: customs question, same reasoning as h4-086.
- h4-096 - OUT information: customs question, same reasoning as h4-086.
- h4-097 - Counted DELIVERY with districts only (Ortachala, Sololaki); Sololaki is a less common district name.
- h4-104 - Counted PRICE; Moscow is only where the father used to buy; 'just moved here' + Tbilisi puts the need in Tbilisi.
- h4-132 - Counted PURCHASE; Cyrillic brand 'Оземпик' inside an English post (mixed_script).

Case names used beyond the suggested list: `other_city` (need in another city, Tbilisi mentioned only as where the drug was seen), `experience` (personal story, no request), `news`, `seller_ad` (plain stock ad or courier-service ad), `translit` (Latin transliteration of a Russian brand in an English post).
