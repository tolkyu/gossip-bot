# UX: потоки та тексти

Усі тексти живуть у `bot/texts.py` (звичайний текст, `parse_mode=None`). Голос: їдка оповідачка в стилі Gossip Girl, коротко, до користувача на «ти» без роду. Абсолютної анонімності ніде не обіцяємо.

## Потоки

| Потік | Крок | Константа(и) |
|---|---|---|
| Старт | `/start`, учасник | `WELCOME` + меню `BTN_TELL/MY/STATS/HELP/GROUPS` |
| Старт | не учасник / перевірка недоступна | `NOT_MEMBER` / `MEMBERSHIP_UNAVAILABLE` |
| Плітка | «Розповісти плітку» | `PROMPT_GOSSIP`, потім `IDENTIFY_WARNING` |
| Плітка | надіслано контент | `PREVIEW_HEADER` + `BTN_PUBLISH/EDIT/CANCEL` |
| Плітка | невалідне | `UNSUPPORTED_CONTENT`, `ALBUM_REJECTED`, `TOO_LONG_TEXT/CAPTION`, `EMPTY_CONTENT` |
| Плітка | редагувати / скасувати | `EDIT_PROMPT` / `CANCELLED`, `NOTHING_TO_CANCEL` |
| Публікація | успіх | `PUBLISH_SUCCESS` |
| Публікація | ліміти | `COOLDOWN{seconds}`, `DAILY_LIMIT{limit}` |
| Публікація | точна відмова (чернетка лишається) | `PUBLISH_FAILED` |
| Публікація | неоднозначно (без повтору) | `PUBLISH_UNKNOWN` |
| Публікація | застаріла кнопка / дубль | `DRAFT_EXPIRED(_ALERT)`, `ALREADY_PUBLISHING(_ALERT)` |
| Відповідь | deep link `r_<token>_<n>` (старий `r_<n>`: лише стара група) | `PROMPT_REPLY{parent}`, `PREVIEW_REPLY_HEADER`, `REPLY_SUCCESS` |
| Відповідь | батьківської нема / лінк хибний | `PARENT_GONE` / `DEEPLINK_INVALID` |
| Мої плітки | список, пагінація | `MY_HEADER`, `MY_ITEM(_NO_LINK)`, `MY_PAGE`, `BTN_OLDER/NEWER`, `MY_EMPTY` |
| Видалення | підтвердження | `DELETE_CONFIRM` + `BTN_DELETE_CONFIRM/KEEP` |
| Видалення | результат | `DELETE_SUCCESS`, `DELETE_FAILED`, `DELETE_UNCLEAR`, `DELETE_NOT_FOUND_ALERT`, `DELETE_CANCELLED` |
| Скарга | `p_<token>_<n>` | `REPORT_CONFIRM` -> `REPORT_SUCCESS`; `REPORT_ALREADY`, `REPORT_LIMIT`, `REPORT_UNAVAILABLE` |
| Модерація | сповіщення адмінам | `ADMIN_NOTIFY` / `ADMIN_NOTIFY_NO_LINK` + `BTN_MOD_DELETE/DISMISS` |
| Модерація | `/moderation` | `MOD_LIST_HEADER`, `MOD_ITEM(_NO_LINK)`, `MOD_EMPTY`, `MOD_DELETED/DISMISSED/DONE`, `NOT_ADMIN` |
| Статистика | меню | `STATS` (поля `gossip_today/week/total`, `replies_today/week`) |
| Довідка | «Як це працює» / `/help` | `HELP_PARTS`: два повідомлення (як працює + правила; чесна приватність) |
| Команди | `/start`, `/menu`, `/gossip`, `/confess`, `/poll`, `/mygossips`, `/groups`, `/stats`, `/rules`, `/privacy`, `/help`, `/cancel` | `COMMANDS` (єдине джерело для реєстрації та фільтрів); кнопка = команда (один обробник) |
| Команди | `/menu`, `/rules`, `/privacy` | `MENU_TEXT`; `RULES_INTRO` + `RULES`; `HELP_PRIVACY` |
| Команди | `/cancel` | `CANCELLED` + меню лише учаснику; `ALREADY_PUBLISHING` під час відправки; без чернетки `NOTHING_TO_CANCEL` |
| Навігація | «🏠 Головне меню» (`mn`) на списку, видаленні, скарзі, модерації | `BTN_HOME`, `MENU_TEXT`; чернетку ASK/PREVIEW скасовує з `DRAFT_DISCARDED`, SENDING не чіпає |
| Інше | помилка / невідомий ввід / стара кнопка | `UNEXPECTED_ERROR`, `UNKNOWN_INPUT`, `STALE_BUTTON_ALERT` |

## Правила для коду

- Групові пости: `render_post(number, intro, body)` і `render_reply(number, parent, body)`. Порожнє тіло (медіа без підпису) не лишає подвійного проміжку. `INTROS` обирає код.
- Номер публікації форматується `{number:03d}`; усі шаблони `str.format` з іменованими полями.
- Числа у тексті сформульовані без відмінювання («секунд: {seconds}», «максимум {limit}»).
- Кожне повідомлення менше 900 символів; тексти `*_ALERT` не довші за 190 (ліміт callback alert).
- Ліміти в `PROMPT_*`: `text_limit` = 3500, `caption_limit` = 800 (одиниці UTF-16, D8); `actual` у `TOO_LONG_*` рахується так само.
- `{link}`, `{date}` підставляє код; для `unknown` публікацій використовуйте варіанти `*_NO_LINK`.
- Користувацький текст не вставляється в службові повідомлення; логи не містять текстів (D14).

## Реліз 1.1 (R63-R69)

| Потік | Крок | Константа(и) |
|---|---|---|
| Зізнання | `🕯 Зізнатися` / `/confess` | `PROMPT_CONFESS`, `PREVIEW_CONFESSION_HEADER`, `CONFESSION_SUCCESS`; пост `POST_CONFESSION(_NO_BODY)` |
| Опитування | `🗳 Опитування` / `/poll` | `PROMPT_POLL`, `PREVIEW_POLL_HEADER` (прев'ю лише текст: питання й `PREVIEW_POLL_OPTION`), `POLL_SUCCESS` |
| Опитування | відмови | `POLL_UNSUPPORTED`, `POLL_OPTION_COUNT`, `POLL_QUESTION_LONG`, `POLL_OPTION_LONG`, `POLL_DUPLICATE` |
| Зникнення | кнопка `BTN_TTL` у прев'ю (цикл `TTL_LABELS`) | рядок у пості `TTL_LINE`; після успіху `TTL_NOTE` (чесно: відповіді, скриншоти, сповіщення лишаються); якщо кнопку не вдалося оновити, `TTL_RESENT` |
| Зникнення | невідомий результат відправки | `PUBLISH_UNKNOWN` + `PUBLISH_UNKNOWN_TTL` (сама не зникне) |
| Мої плітки | формат і час зникнення | `MY_KIND_CONFESSION/POLL`, `MY_ITEM_TTL` |
| Статистика | додаткові рядки | `STATS_FORMATS` після `STATS` |

Прев'ю публікації не містить рядка `⏳`: обраний крок видно лише на кнопці; рядок з'являється в опублікованому тексті (в опитуванні він усередині питання).

## Реліз 2.0: кілька груп (R81-R84)

Назва групи завжди звичайний текст з «» (очищений: без керувальних і bidi-символів, до 64 символів). Якщо в користувача 2+ груп-кандидатів, назва йде з датою реєстрації («Бета» (додана 30.11.2026)); однакові підписи нумеруються `#1`, `#2`. Фінальне прев'ю завжди з назвою і датою. Стара група без назви показується як «група без назви».

| Потік | Крок | Константа(и) |
|---|---|---|
| Вибір | кілька груп, жодної не вибрано; кнопка «👥 Мої групи» / `/groups` | `GROUPS_ASK` / `GROUPS_LIST`, кнопки `sg:<token>` (`BTN_CURRENT` для поточної) |
| Вибір | група обрана | `GROUP_SELECTED` + меню; чернетку ASK/PREVIEW з попередньої групи скасовано з `DRAFT_DISCARDED` (один раз); під час відправки `ALREADY_PUBLISHING(_ALERT)` |
| Посилання | `j_/g_/c_/r_<token>` на іншу групу, коли є ще одна перевірена | `LINK_OTHER_GROUP` + `BTN_LINK_CONFIRM`; нічого не починається до натискання |
| Посилання | перемикання без підтвердження (інших груп нема) | перша відповідь з `NOW_IN_GROUP`; промпт у кінці: `IN_GROUP` |
| Посилання | невідомий токен, чужа група, не учасник | один і той самий `NOT_MEMBER` |
| Посилання | учасник, але група не активна | `BOT_UNAVAILABLE` |
| Посилання | старі `g`, `c`, `r_<n>`, `p_<n>` | лише стара група; без неї `LINK_UNAVAILABLE` (кнопки: `STALE_BUTTON_ALERT`) |
| Промпт | початок чернетки | рядок `IN_GROUP` в кінці промпту |
| Прев'ю | перед публікацією | `PREVIEW_GROUP` в кінці прев'ю (назва і дата завжди) |
| Результати | успіх, помилки, мої плітки, статистика, видалення, скарги, модерація | перший рядок `IN_GROUP`, коли кандидатів 2+ |
| Модерація | `/moderation` з кількома групами | `MOD_GROUP_HEADER{label}` над скаргами кожної групи; кнопки `mo:d|x:<token>:<n>` |
| Група | вітання після активації | `WELCOME_GROUP` + кнопка `BTN_WELCOME` (`j_<token>`), раз на 24 год, лише для нової групи, не для старої |
| Зникнення | чесне застереження | `TTL_NOTE`: потрібно, щоб бот працював і мав право видаляти повідомлення |
