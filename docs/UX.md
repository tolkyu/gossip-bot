# UX: потоки та тексти

Усі тексти живуть у `bot/texts.py` (звичайний текст, `parse_mode=None`). Голос: їдка оповідачка в стилі Gossip Girl, коротко, до користувача на «ти» без роду. Абсолютної анонімності ніде не обіцяємо.

## Потоки

| Потік | Крок | Константа(и) |
|---|---|---|
| Старт | `/start`, учасник | `WELCOME` + меню `BTN_TELL/MY/STATS/HELP` |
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
| Відповідь | deep link `r_<id>` | `PROMPT_REPLY{parent}`, `PREVIEW_REPLY_HEADER`, `REPLY_SUCCESS` |
| Відповідь | батьківської нема / лінк хибний | `PARENT_GONE` / `DEEPLINK_INVALID` |
| Мої плітки | список, пагінація | `MY_HEADER`, `MY_ITEM(_NO_LINK)`, `MY_PAGE`, `BTN_OLDER/NEWER`, `MY_EMPTY` |
| Видалення | підтвердження | `DELETE_CONFIRM` + `BTN_DELETE_CONFIRM/KEEP` |
| Видалення | результат | `DELETE_SUCCESS`, `DELETE_FAILED`, `DELETE_UNCLEAR`, `DELETE_NOT_FOUND_ALERT`, `DELETE_CANCELLED` |
| Скарга | `p_<id>` | `REPORT_CONFIRM` -> `REPORT_SUCCESS`; `REPORT_ALREADY`, `REPORT_LIMIT`, `REPORT_UNAVAILABLE` |
| Модерація | сповіщення адмінам | `ADMIN_NOTIFY` / `ADMIN_NOTIFY_NO_LINK` + `BTN_MOD_DELETE/DISMISS` |
| Модерація | `/moderation` | `MOD_LIST_HEADER`, `MOD_ITEM(_NO_LINK)`, `MOD_EMPTY`, `MOD_DELETED/DISMISSED/DONE`, `NOT_ADMIN` |
| Статистика | меню | `STATS` (поля `gossip_today/week/total`, `replies_today/week`) |
| Довідка | «Як це працює» / `/help` | `HELP_PARTS`: два повідомлення (як працює + правила; чесна приватність) |
| Команди | `/start`, `/menu`, `/gossip`, `/mygossips`, `/stats`, `/rules`, `/privacy`, `/help`, `/cancel` | `COMMANDS` (єдине джерело для реєстрації та фільтрів); кнопка = команда (один обробник) |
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
