"""Тексты клиентского бота «ФармМост | Тбилиси» на трёх языках (RU / KA / EN).

Грузинский и английский — перевод разработчика: перед запуском их должен
вычитать носитель языка, а условия и согласие — юрист (ЧЕРНОВИК).
В шаблонах грузинского текста подстановки ({drug}, {contact}) стоят без
падежных окончаний, чтобы не ломать грамматику.

Названия препаратов — торговые названия из словаря проекта
(config/threads/medicine_tbilisi.yaml): система не сопоставляет их с
веществами и не предлагает замен.
"""

LANGS = ("ru", "ka", "en")
DEFAULT_LANG = "ru"
LANG_BUTTONS = (("ru", "🇷🇺 Русский"), ("ka", "🇬🇪 ქართული"), ("en", "🇬🇧 English"))
LANG_PROMPT = (
    "💊 ФармМост | Тбилиси\n\n"
    "Выберите язык · აირჩიეთ ენა · Choose a language"
)

BRAND = {"ru": "ФармМост", "ka": "PharmBridge", "en": "PharmBridge"}

DRUG_LABELS: dict[str, dict[str, str]] = {
    "ru": {
        "mounjaro": "Мунджаро", "ozempic": "Оземпик", "saxenda": "Саксенда", "wegovy": "Вегови",
        "keppra": "Кеппра", "tirzetta": "Тирзетта", "sedzharo": "Седжаро", "other": "другой (нет в списке)",
    },
    "ka": {
        "mounjaro": "მუნჯარო", "ozempic": "ოზემპიკი", "saxenda": "საქსენდა", "wegovy": "ვეგოვი",
        "keppra": "კეპრა", "tirzetta": "ტირზეტა", "sedzharo": "სეჯარო", "other": "სხვა (სიაში არ არის)",
    },
    "en": {
        "mounjaro": "Mounjaro", "ozempic": "Ozempic", "saxenda": "Saxenda", "wegovy": "Wegovy",
        "keppra": "Keppra", "tirzetta": "Tirzetta", "sedzharo": "Sedzharo", "other": "other (not listed)",
    },
}

QUESTION_LABELS: dict[str, dict[str, str]] = {
    "ru": {"availability": "Наличие", "price": "Стоимость", "delivery": "Доставка"},
    "ka": {"availability": "ხელმისაწვდომობა", "price": "ფასი", "delivery": "მიწოდება"},
    "en": {"availability": "Availability", "price": "Price", "delivery": "Delivery"},
}

_T: dict[str, dict[str, str]] = {
    "btn_start": {"ru": "▶️ Начать опрос", "ka": "▶️ გამოკითხვის დაწყება", "en": "▶️ Start the survey"},
    "btn_lang": {"ru": "🌐 Язык", "ka": "🌐 ენა", "en": "🌐 Language"},
    "btn_cancel": {"ru": "✖️ Отмена", "ka": "✖️ გაუქმება", "en": "✖️ Cancel"},
    "btn_back": {"ru": "⬅️ Назад", "ka": "⬅️ უკან", "en": "⬅️ Back"},
    "btn_operator": {"ru": "💬 Связаться с оператором", "ka": "💬 ოპერატორთან დაკავშირება", "en": "💬 Contact an operator"},
    "btn_finish": {"ru": "Готово", "ka": "დასრულება", "en": "Done"},
    "btn_agree": {"ru": "✅ Согласен, оставить контакт", "ka": "✅ ვეთანხმები, დავტოვებ კონტაქტს", "en": "✅ I agree, leave a contact"},
    "btn_decline": {"ru": "Нет, спасибо", "ka": "არა, გმადლობთ", "en": "No, thanks"},
    "btn_send": {"ru": "📨 Отправить", "ka": "📨 გაგზავნა", "en": "📨 Send"},
    "btn_use_me": {"ru": "Использовать {username}", "ka": "გამოიყენეთ {username}", "en": "Use {username}"},
    "btn_withdraw": {"ru": "↩️ Отозвать заявку", "ka": "↩️ განაცხადის გაუქმება", "en": "↩️ Withdraw the request"},
    "btn_tbilisi": {"ru": "Тбилиси", "ka": "თბილისი", "en": "Tbilisi"},
    "btn_other_city": {"ru": "Другой город", "ka": "სხვა ქალაქი", "en": "Another city"},
    "btn_other_drug": {"ru": "Другого нет в списке", "ka": "სიაში არ არის", "en": "Not in the list"},
    "intro": {
        "ru": (
            "💊 ФармМост — короткий анонимный опрос (3 шага)\n\n"
            "Мы узнаём, какие препараты ищут в Тбилиси, чтобы понять спрос.\n"
            "• Мы ничего не продаём, не консультируем по лечению и не обещаем наличие, цену или доставку.\n"
            "• Опрос без контактов: имя, телефон и Telegram не сохраняются.\n"
            "• Диагнозы, рецепты и фото не нужны — просто выберите варианты."
        ),
        "ka": (
            "💊 PharmBridge — მოკლე ანონიმური გამოკითხვა (3 ნაბიჯი)\n\n"
            "ვიკვლევთ, რა მედიკამენტებს ეძებენ თბილისში, რომ მოთხოვნა გავიგოთ.\n"
            "• არაფერს ვყიდით, სამედიცინო კონსულტაციას არ ვუწევთ და არ გპირდებით მედიკამენტის "
            "ხელმისაწვდომობას, ფასს ან მიწოდებას.\n"
            "• გამოკითხვა კონტაქტების გარეშეა: სახელი, ტელეფონი და Telegram არ ინახება.\n"
            "• დიაგნოზი, რეცეპტი და ფოტო საჭირო არ არის — უბრალოდ აირჩიეთ ვარიანტები."
        ),
        "en": (
            "💊 PharmBridge — a short anonymous survey (3 steps)\n\n"
            "We want to understand which medicines people look for in Tbilisi.\n"
            "• We sell nothing, give no medical advice and promise no availability, price or delivery.\n"
            "• The survey has no contacts: your name, phone and Telegram are not stored.\n"
            "• No diagnoses, prescriptions or photos are needed — just tap the options."
        ),
    },
    "test_mode": {
        "ru": "🧪 Тестовый режим: ответы помечаются как тестовые.",
        "ka": "🧪 სატესტო რეჟიმი: პასუხები სატესტოდ მოინიშნება.",
        "en": "🧪 Test mode: answers are marked as test data.",
    },
    "step_city": {
        "ru": "Шаг 1 из 3. Где вам нужен препарат?",
        "ka": "ნაბიჯი 1 / 3. სად გჭირდებათ მედიკამენტი?",
        "en": "Step 1 of 3. Where do you need the medicine?",
    },
    "step_drug": {
        "ru": "Шаг 2 из 3. Какой препарат?",
        "ka": "ნაბიჯი 2 / 3. რომელი მედიკამენტი?",
        "en": "Step 2 of 3. Which medicine?",
    },
    "step_question": {
        "ru": "Шаг 3 из 3. Что вас интересует — {drug}?",
        "ka": "ნაბიჯი 3 / 3. რა გაინტერესებთ? მედიკამენტი: {drug}",
        "en": "Step 3 of 3. What would you like to know about {drug}?",
    },
    "out_of_area": {
        "ru": "Спасибо! Сейчас опрос только по Тбилиси. Учтён только факт ответа «другой город», без подробностей.",
        "ka": "გმადლობთ! ამჟამად გამოკითხვა მხოლოდ თბილისს ეხება. აღირიცხა მხოლოდ პასუხი „სხვა ქალაქი“, დეტალების გარეშე.",
        "en": "Thank you! The survey currently covers Tbilisi only. We recorded only the answer “another city”, with no details.",
    },
    "saved": {
        "ru": (
            "✅ Спасибо! Ответ записан анонимно: Тбилиси · {drug} · {question}.\n\n"
            "Мы не продаём препараты и не обещаем наличие, цену или доставку.\n"
            "Если хотите, чтобы оператор связался с вами, — это отдельный шаг, сначала покажем условия."
        ),
        "ka": (
            "✅ გმადლობთ! პასუხი ანონიმურად ჩაიწერა: თბილისი · {drug} · {question}.\n\n"
            "მედიკამენტებს არ ვყიდით და არ გპირდებით ხელმისაწვდომობას, ფასს ან მიწოდებას.\n"
            "თუ გსურთ, რომ ოპერატორი დაგიკავშირდეთ, ეს ცალკე ნაბიჯია — ჯერ პირობებს გაჩვენებთ."
        ),
        "en": (
            "✅ Thank you! Your answer was recorded anonymously: Tbilisi · {drug} · {question}.\n\n"
            "We do not sell medicines and promise no availability, price or delivery.\n"
            "If you want an operator to contact you, that is a separate step — we will show the terms first."
        ),
    },
    "terms": {
        "ru": (
            "💬 Связь с оператором — по желанию\n\n"
            "Условия (черновик, требует юридической проверки):\n"
            "• Оператор — человек из команды. Он может рассказать, что известно о наличии, цене или доставке "
            "«{drug}» в Тбилиси. Это не продажа, не бронь, не медицинская консультация и не гарантия. Платежей нет.\n"
            "• Для связи нужен ваш Telegram @username или телефон. Храним его не дольше {days} дней, только для ответа; "
            "после закрытия заявки или по вашей просьбе удаляем сразу.\n"
            "• Анонимный ответ опроса с контактом не связывается; оператору передаются только препарат и вопрос.\n"
            "• Не присылайте диагнозы, рецепты и фото."
        ),
        "ka": (
            "💬 ოპერატორთან დაკავშირება — სურვილისამებრ\n\n"
            "პირობები (პროექტი, საჭიროებს იურიდიულ შემოწმებას):\n"
            "• ოპერატორი ჩვენი გუნდის წევრია. მას შეუძლია გითხრათ, რა არის ცნობილი თბილისში მედიკამენტზე "
            "„{drug}“: ხელმისაწვდომობა, ფასი ან მიწოდება. ეს არ არის გაყიდვა, დაჯავშნა, სამედიცინო კონსულტაცია "
            "ან გარანტია. გადახდები არ არის.\n"
            "• დასაკავშირებლად საჭიროა თქვენი Telegram @username ან ტელეფონი. ვინახავთ არაუმეტეს {days} დღისა, "
            "მხოლოდ პასუხისთვის; განაცხადის დახურვისას ან თქვენი თხოვნით მაშინვე ვშლით.\n"
            "• გამოკითხვის ანონიმური პასუხი კონტაქტს არ უკავშირდება; ოპერატორს გადაეცემა მხოლოდ მედიკამენტი და შეკითხვა.\n"
            "• ნუ გამოგზავნით დიაგნოზს, რეცეპტს ან ფოტოს."
        ),
        "en": (
            "💬 Contact an operator — optional\n\n"
            "Terms (draft, requires legal review):\n"
            "• The operator is a member of our team. They can tell you what is known about the availability, price "
            "or delivery of “{drug}” in Tbilisi. This is not a sale, a reservation, medical advice or a guarantee. "
            "There are no payments.\n"
            "• To contact you we need your Telegram @username or phone number. We keep it for no longer than {days} "
            "days and only to reply; we delete it as soon as the request is closed or when you ask.\n"
            "• Your anonymous survey answer is not linked to the contact; the operator receives only the medicine and "
            "the question.\n"
            "• Please do not send diagnoses, prescriptions or photos."
        ),
    },
    "ask_contact": {
        "ru": "Напишите @username или телефон (например, +995 5XX XXX XXX).",
        "ka": "დაწერეთ @username ან ტელეფონი (მაგალითად, +995 5XX XXX XXX).",
        "en": "Type your @username or phone number (for example, +995 5XX XXX XXX).",
    },
    "ask_contact_me": {
        "ru": "Или нажмите кнопку с вашим @username.",
        "ka": "ან დააჭირეთ ღილაკს თქვენი @username-ით.",
        "en": "Or tap the button with your @username.",
    },
    "bad_contact": {
        "ru": "Не похоже на @username или телефон. Напишите только контакт — без другого текста.",
        "ka": "ეს არ ჰგავს @username-ს ან ტელეფონს. დაწერეთ მხოლოდ კონტაქტი, სხვა ტექსტის გარეშე.",
        "en": "That doesn't look like an @username or a phone number. Please type only the contact, no other text.",
    },
    "confirm": {
        "ru": "Проверьте: оператор свяжется по {contact} насчёт «{drug}» · {question} (Тбилиси).",
        "ka": "შეამოწმეთ. კონტაქტი: {contact}. მედიკამენტი: {drug}. შეკითხვა: {question} (თბილისი). ოპერატორი ამ კონტაქტით დაგიკავშირდებათ.",
        "en": "Please check: the operator will contact you at {contact} about “{drug}” · {question} (Tbilisi).",
    },
    "done": {
        "ru": (
            "📨 Заявка передана оператору.\n"
            "Это не заказ и не бронь: оператор только ответит на ваш вопрос. Контакт хранится не дольше {days} дней. "
            "Если передумаете — нажмите «↩️ Отозвать заявку», контакт будет удалён."
        ),
        "ka": (
            "📨 განაცხადი ოპერატორს გადაეცა.\n"
            "ეს არ არის შეკვეთა ან დაჯავშნა: ოპერატორი მხოლოდ თქვენს შეკითხვას უპასუხებს. კონტაქტი ინახება "
            "არაუმეტეს {days} დღისა. თუ გადაიფიქრებთ, დააჭირეთ „↩️ განაცხადის გაუქმება“ — კონტაქტი წაიშლება."
        ),
        "en": (
            "📨 Your request has been passed to an operator.\n"
            "This is not an order or a reservation: the operator will only answer your question. The contact is kept "
            "for no longer than {days} days. If you change your mind, tap “↩️ Withdraw the request” and the contact "
            "will be deleted."
        ),
    },
    "test_data": {"ru": "🧪 Тестовые данные.", "ka": "🧪 სატესტო მონაცემები.", "en": "🧪 Test data."},
    "declined": {
        "ru": "Хорошо, контакт не сохранён. Анонимный ответ опроса учтён. Спасибо!",
        "ka": "კარგი, კონტაქტი არ შეინახა. გამოკითხვის ანონიმური პასუხი აღრიცხულია. გმადლობთ!",
        "en": "OK, no contact was saved. Your anonymous survey answer is counted. Thank you!",
    },
    "finished": {
        "ru": "Спасибо! Анонимный ответ учтён.",
        "ka": "გმადლობთ! ანონიმური პასუხი აღრიცხულია.",
        "en": "Thank you! Your anonymous answer is counted.",
    },
    "use_buttons": {
        "ru": "Пожалуйста, выберите вариант кнопкой — текст на этом шаге не сохраняется.",
        "ka": "გთხოვთ, აირჩიოთ ვარიანტი ღილაკით — ამ ნაბიჯზე ტექსტი არ ინახება.",
        "en": "Please choose an option with a button — text is not saved at this step.",
    },
    "no_media": {
        "ru": "Фото, файлы и голосовые не принимаем — они не нужны. Пожалуйста, используйте кнопки.",
        "ka": "ფოტოს, ფაილებს და ხმოვან შეტყობინებებს არ ვიღებთ — ისინი საჭირო არ არის. გთხოვთ, გამოიყენოთ ღილაკები.",
        "en": "We don't accept photos, files or voice messages — they are not needed. Please use the buttons.",
    },
    "stale": {
        "ru": "Эта кнопка уже неактуальна.",
        "ka": "ეს ღილაკი აღარ მოქმედებს.",
        "en": "This button is no longer active.",
    },
    "cancelled_saved": {
        "ru": "Отменено. Анонимный ответ опроса учтён, контакт не сохранён.",
        "ka": "გაუქმდა. გამოკითხვის ანონიმური პასუხი აღრიცხულია, კონტაქტი არ შეინახა.",
        "en": "Cancelled. Your anonymous survey answer is counted; no contact was saved.",
    },
    "cancelled_nothing": {
        "ru": "Отменено. Ничего не сохранено.",
        "ka": "გაუქმდა. არაფერი შეინახა.",
        "en": "Cancelled. Nothing was saved.",
    },
    "withdrawn": {
        "ru": "↩️ Заявка отозвана, контакт удалён. Анонимный ответ опроса (без контакта) остаётся в статистике.",
        "ka": "↩️ განაცხადი გაუქმდა, კონტაქტი წაიშალა. გამოკითხვის ანონიმური პასუხი (კონტაქტის გარეშე) სტატისტიკაში რჩება.",
        "en": "↩️ The request is withdrawn and the contact is deleted. Your anonymous survey answer (without a contact) stays in the statistics.",
    },
    "withdraw_gone": {
        "ru": "Заявка уже закрыта или удалена — контакт не хранится.",
        "ka": "განაცხადი უკვე დახურულია ან წაშლილია — კონტაქტი არ ინახება.",
        "en": "This request is already closed or deleted — the contact is not stored.",
    },
    "again": {
        "ru": "Пройти опрос ещё раз — /start.",
        "ka": "გამოკითხვის თავიდან გასავლელად — /start.",
        "en": "To take the survey again — /start.",
    },
    "limit_surveys": {
        "ru": "Сегодня из этого чата уже оставлено несколько ответов. Спасибо! Попробуйте завтра.",
        "ka": "დღეს ამ ჩატიდან უკვე რამდენიმე პასუხი გაიგზავნა. გმადლობთ! სცადეთ ხვალ.",
        "en": "Several answers have already been sent from this chat today. Thank you! Please try again tomorrow.",
    },
    "limit_contacts": {
        "ru": "Сегодня из этого чата уже оставлены заявки на связь. Оператор ответит на них; новую можно оставить завтра.",
        "ka": "დღეს ამ ჩატიდან დაკავშირების განაცხადები უკვე დატოვებულია. ოპერატორი მათ უპასუხებს; ახალი ხვალ შეგიძლიათ.",
        "en": "Contact requests have already been left from this chat today. The operator will answer them; you can leave a new one tomorrow.",
    },
    "help": {
        "ru": (
            "ℹ️ ФармМост | Тбилиси — анонимный опрос о спросе на препараты.\n\n"
            "/start — пройти опрос\n/cancel — отменить текущий шаг\n\n"
            "Мы ничего не продаём, не принимаем оплату, не доставляем и не консультируем по лечению. "
            "Заявку на связь можно отозвать кнопкой «↩️ Отозвать заявку» в сообщении о заявке "
            "или попросив оператора."
        ),
        "ka": (
            "ℹ️ PharmBridge | თბილისი — ანონიმური გამოკითხვა მედიკამენტებზე მოთხოვნის შესახებ.\n\n"
            "/start — გამოკითხვის გავლა\n/cancel — მიმდინარე ნაბიჯის გაუქმება\n\n"
            "არაფერს ვყიდით, გადახდას არ ვიღებთ, არ ვაწვდით და სამედიცინო კონსულტაციას არ ვუწევთ. "
            "დაკავშირების განაცხადის გაუქმება შეგიძლიათ ღილაკით „↩️ განაცხადის გაუქმება“ "
            "ან ოპერატორის თხოვნით."
        ),
        "en": (
            "ℹ️ PharmBridge | Tbilisi — an anonymous survey about demand for medicines.\n\n"
            "/start — take the survey\n/cancel — cancel the current step\n\n"
            "We sell nothing, accept no payments, deliver nothing and give no medical advice. "
            "You can withdraw a contact request with the “↩️ Withdraw the request” button in the request "
            "message or by asking the operator."
        ),
    },
}


def t(key: str, lang: str, **kwargs) -> str:
    texts = _T[key]
    text = texts.get(lang) or texts[DEFAULT_LANG]
    return text.format(**kwargs) if kwargs else text


def drug_label(slug: str | None, lang: str) -> str:
    if slug is None:
        return "—"
    labels = DRUG_LABELS.get(lang) or DRUG_LABELS[DEFAULT_LANG]
    return labels.get(slug) or DRUG_LABELS[DEFAULT_LANG].get(slug) or slug


def question_label(key: str | None, lang: str) -> str:
    if key is None:
        return "—"
    labels = QUESTION_LABELS.get(lang) or QUESTION_LABELS[DEFAULT_LANG]
    return labels.get(key, key)


def all_keys() -> list[str]:
    return list(_T)
