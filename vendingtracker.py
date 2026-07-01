import asyncio
import aiohttp
import os
import time
import logging
from maxapi import Bot, Dispatcher
from maxapi.types import BotStarted, Command, MessageCreated, MessageCallback, CallbackButton
from maxapi.utils.inline_keyboard import InlineKeyboardBuilder
from dotenv import load_dotenv
import db

load_dotenv()

MAX_TOKEN = os.getenv('MAX_TOKEN')

API_BASE = 'https://platform.offset-partners.ru/api'
API_ORIGIN = 'https://platform.linkit24.ru'

MONITOR_TICK_SECONDS = 30

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(levelname)s %(message)s'
)
log = logging.getLogger(__name__)

bot = Bot(MAX_TOKEN)
dp = Dispatcher()

_stations_cache = {}
_last_checked = {}
_last_channel_state = {}

ALERT_CHANNELS = [
    {'key': 'net', 'label': 'Связь с автоматом'},
    {'key': 'monitor', 'label': 'Монитор'},
    {'key': 'terminal', 'label': 'Терминал'}
]


def _headers(bearer_token=None):
    headers = {
        'Accept': 'application/json, text/plain, */*',
        'Accept-Language': 'ru-RU,ru;q=0.8',
        'Content-Type': 'application/json',
        'Origin': API_ORIGIN,
        'Referer': API_ORIGIN + '/',
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'
    }

    if bearer_token:
        headers['Authorization'] = f'Bearer {bearer_token}'

    return headers

async def lk_login(session, email, password):
    async with session.post(
        f'{API_BASE}/auth/login',
        json={
            'email': email,
            'password': password,
            'origin': 'platform.linkit24.ru'
        },
        headers=_headers()
    ) as resp:
        if resp.status != 200:
            text = await resp.text()

            raise RuntimeError(f'LK login failed ({resp.status}): {text[:200]}')

        data = await resp.json()

    token = data['token']

    stations = [
        {
            'name': s['name'],
            'place': s.get('data', {}).get('place', '—')
        }
        for s in data.get('user', {}).get('stations', [])
    ]

    return token, stations

async def get_station_status(session, bearer_token, domain_name):
    async with session.post(
        f'{API_BASE}/gateway/get_station_statuses',
        json={'domain_name': domain_name},
        headers=_headers(bearer_token=bearer_token)
    ) as resp:
        if resp.status in (401, 403):
            raise PermissionError(resp.status)

        if resp.status != 200:
            text = await resp.text()

            raise RuntimeError(f'Status request failed ({resp.status}): {text[:200]}')

        return await resp.json()

async def _ensure_logged_in(session, user_row):
    max_user_id = user_row['max_user_id']
    token = user_row.get('bearer_token')

    if token and max_user_id in _stations_cache:
        return token

    token, stations = await lk_login(session, user_row['email'], user_row['password'])

    await db.set_bearer_token(max_user_id, token)

    _stations_cache[max_user_id] = stations

    return token

def _humanize_bool_status(value, true_text='В норме', false_text='Отключен'):
    if isinstance(value, bool):
        return true_text if value else false_text

    if value is None:
        return '—'

    return value

def format_status(data, station_name):
    online = data.get('deviceNet', False)

    icon = '🟢' if online else '🔴'
    state = 'В сети' if online else 'НЕТ СВЯЗИ'

    location = data.get('location', {})
    place = location.get('place') or location.get('legal_address') or '—'

    ping = data.get('ping', {})
    last_online = ping.get('last_online', '—')

    printer = data.get('printer_status', {})
    pr_state = _humanize_bool_status(printer.get('status', '—'), false_text='Отключен')

    toner = data.get('printer_toner', {})
    toner_level = toner.get('level')
    toner_status_raw = toner.get('status', '—')

    if isinstance(toner_level, bool) or toner_level is None:
        toner_pct = '—'

    else:
        toner_pct = toner_level

    if isinstance(toner_status_raw, bool) and not toner_status_raw:
        toner_line = '—'

    else:
        toner_ok = _humanize_bool_status(toner_status_raw, false_text='Не в сети')
        toner_line = f'{toner_pct}% ({toner_ok})'

    pages = data.get('printer_pages', {})
    pages_n = pages.get('pages', '—')

    stat = data.get('last_statistic', {})
    sheets = stat.get('sheets_left', '—')

    monitor = data.get('monitor_status', {})
    mon_msg = _humanize_bool_status(monitor.get('message', '—'), false_text='Не в сети')

    terminal = data.get('terminal_status', {})
    term_msg = _humanize_bool_status(terminal.get('message', '—'), false_text='Не в сети')

    ver = data.get('version', {})
    ver_msg = _humanize_bool_status(ver.get('message', '—'), false_text='Не в сети')

    tx = data.get('last_transaction', {}).get('data', {})
    tx_time = tx.get('created_at', '—')
    tx_amt = tx.get('amount', '—')
    tx_pay = tx.get('pay_method', '—')

    lines = [
        f'{icon} {station_name}',
        f'Адрес: {place}',
        f'Сеть: {state}',
        f'Последний сигнал: {last_online}',
        '',
        '🖨 Принтер',
        f'  Состояние: {pr_state}',
        f'  Тонер: {toner_line}',
        f'  Страниц распечатано: {pages_n}',
        f'  Листов в лотке: {sheets}',
        '',
        f'🖥 Монитор: {mon_msg}',
        f'💳 Терминал: {term_msg}',
        f'⚙️  Версия ПО: {ver_msg}',
        '',
        '🕓 Последняя транзакция',
        f'  Время: {tx_time}',
        f'  Сумма: {tx_amt} руб.',
        f'  Способ оплаты: {tx_pay}'
    ]

    return '\n'.join(lines)

async def monitor_loop():
    log.info('Monitor loop started, tick %d sec', MONITOR_TICK_SECONDS)

    async with aiohttp.ClientSession() as session:
        while True:
            users = await db.get_all_users()

            now = time.time()

            for user_row in users:
                max_user_id = user_row['max_user_id']
                interval = user_row['check_interval']

                due_at = _last_checked.get(max_user_id, 0) + interval

                if now < due_at:
                    continue

                _last_checked[max_user_id] = now

                await _check_user_stations(session, user_row)

            await asyncio.sleep(MONITOR_TICK_SECONDS)

def extract_channel_statuses(data):
    monitor = data.get('monitor_status', {})
    terminal = data.get('terminal_status', {})

    return {
        'net': data.get('deviceNet', False),
        'monitor': monitor.get('status', True),
        'terminal': terminal.get('status', True)
    }

async def _check_user_stations(session, user_row):
    max_user_id = user_row['max_user_id']

    try:
        token = await _ensure_logged_in(session, user_row)
    except Exception as ex:
        log.error('Login failed for user %s during monitoring: %s', max_user_id, ex)

        return

    stations = _stations_cache.get(max_user_id, [])

    for station in stations:
        name = station['name']

        try:
            data = await get_station_status(session, token, name)

            current = extract_channel_statuses(data)
            state_key = (max_user_id, name)
            previous = _last_channel_state.get(state_key, {})

            for channel in ALERT_CHANNELS:
                ch_key = channel['key']
                ch_label = channel['label']

                ok_now = current[ch_key]
                was_ok = previous.get(ch_key, True)

                if not ok_now and was_ok:
                    await send_alert(
                        max_user_id,
                        f'⚠️ {ch_label}: проблема со связью!\n'
                        f'Станция: {name}\n'
                        f'Адрес: {station["place"]}'
                    )

                elif ok_now and not was_ok:
                    await send_alert(
                        max_user_id,
                        f'✅ {ch_label}: снова в норме!\n'
                        f'Станция: {name}\n'
                        f'Адрес: {station["place"]}'
                    )

            _last_channel_state[state_key] = current
        except PermissionError:
            log.warning('Token expired for user %s, re-logging in', max_user_id)

            try:
                token, stations_fresh = await lk_login(session, user_row['email'], user_row['password'])

                await db.set_bearer_token(max_user_id, token)

                _stations_cache[max_user_id] = stations_fresh
            except Exception as ex:
                log.error('Re-login failed for user %s: %s', max_user_id, ex)

            return
        except Exception as ex:
            log.error('Monitoring error for user %s, station %s: %s', max_user_id, name, ex)

async def send_alert(max_user_id, text):
    await bot.send_message(user_id=max_user_id, text=text)

def stations_keyboard(stations):
    builder = InlineKeyboardBuilder()

    for s in stations:
        builder.row(CallbackButton(
            text=f'{s["name"]} — {s["place"]}',
            payload=f'status:{s["name"]}'
        ))

    return builder.as_markup()

@dp.bot_started()
async def on_start(event: BotStarted):
    await event.bot.send_message(
        chat_id=event.chat_id,
        text=(
            'Привет! Я слежу за вашими автоматами.\n\n'
            '/login email пароль — подключить личный кабинет\n'
            '/status — посмотреть состояние автомата\n'
            '/interval секунды — настроить периодичность проверки\n'
            '/help — справка'
        )
    )

@dp.message_created(Command('login'))
async def cmd_login(event: MessageCreated, args: list):
    max_user_id = event.message.sender.user_id

    if len(args) != 2:
        await event.message.answer(
            'Использование: /login email пароль\n'
            'Пример: /login user@example.com mypassword'
        )

        return

    email, password = args

    await event.message.answer('Проверяю данные...')

    try:
        async with aiohttp.ClientSession() as session:
            token, stations = await lk_login(session, email, password)
    except Exception as ex:
        log.warning('Login attempt failed for max_user_id %s: %s', max_user_id, ex)

        await event.message.answer(
            'Не удалось войти. Проверьте email и пароль и попробуйте снова.'
        )

        return

    await db.upsert_credentials(max_user_id, email, password)
    await db.set_bearer_token(max_user_id, token)

    _stations_cache[max_user_id] = stations
    _last_checked[max_user_id] = time.time()

    await event.message.answer(
        f'Готово! Личный кабинет подключён, найдено станций: {len(stations)}.\n'
        f'Мониторинг запущен (интервал по умолчанию — {db.DEFAULT_CHECK_INTERVAL} сек).'
    )

@dp.message_created(Command('status'))
async def cmd_status(event: MessageCreated):
    max_user_id = event.message.sender.user_id
    user_row = await db.get_user(max_user_id)

    if not user_row:
        await event.message.answer(
            'Вы ещё не подключили личный кабинет. Используйте /login email пароль.'
        )

        return

    stations = _stations_cache.get(max_user_id)

    if stations is None:
        try:
            async with aiohttp.ClientSession() as session:
                token = await _ensure_logged_in(session, user_row)

                stations = _stations_cache.get(max_user_id, [])
        except Exception as ex:
            log.error('Failed to load stations for user %s: %s', max_user_id, ex)

            await event.message.answer('Не удалось получить список станций. Попробуйте позже.')

            return

    if not stations:
        await event.message.answer('Список станций пуст.')

        return

    if len(stations) == 1:
        await _send_station_status(event.message, max_user_id, stations[0]['name'])

        return

    await event.message.answer(
        'Выберите автомат:',
        attachments=[stations_keyboard(stations)]
    )

@dp.message_created(Command('interval'))
async def cmd_interval(event: MessageCreated, args: list):
    max_user_id = event.message.sender.user_id
    user_row = await db.get_user(max_user_id)

    if not user_row:
        await event.message.answer(
            'Вы ещё не подключили личный кабинет. Используйте /login email пароль.'
        )

        return

    if not args:
        await event.message.answer(
            f'Текущий интервал проверки: {user_row["check_interval"]} сек.\n'
            f'Чтобы изменить: /interval секунды '
            f'(от {db.MIN_CHECK_INTERVAL} до {db.MAX_CHECK_INTERVAL})'
        )

        return

    try:
        seconds = int(args[0])
    except ValueError:
        await event.message.answer('Интервал должен быть числом секунд.')

        return

    if not (db.MIN_CHECK_INTERVAL <= seconds <= db.MAX_CHECK_INTERVAL):
        await event.message.answer(
            f'Интервал должен быть в диапазоне от {db.MIN_CHECK_INTERVAL} '
            f'до {db.MAX_CHECK_INTERVAL} секунд.'
        )

        return

    await db.set_check_interval(max_user_id, seconds)
    await event.message.answer(f'Интервал проверки обновлён: {seconds} сек.')

@dp.message_created(Command('help'))
async def cmd_help(event: MessageCreated):
    max_user_id = event.message.sender.user_id

    user_row = await db.get_user(max_user_id)

    interval = user_row['check_interval'] if user_row else db.DEFAULT_CHECK_INTERVAL

    await event.message.answer(
        '/login email пароль — подключить личный кабинет\n'
        '/status — список автоматов и их состояние\n'
        '/interval секунды — настроить периодичность проверки\n'
        '/help — это сообщение\n\n'
        f'Текущий интервал мониторинга: {interval} сек.'
    )

@dp.message_callback()
async def on_callback(event: MessageCallback):
    payload = event.callback.payload or ''

    if not payload.startswith('status:'):
        return

    max_user_id = event.callback.user.user_id
    machine_name = payload[len('status:'):]

    await _send_station_status(event.message, max_user_id, machine_name)

async def _send_station_status(message, max_user_id, machine_name):
    await message.answer('Запрашиваю статус...')

    user_row = await db.get_user(max_user_id)

    if not user_row:
        await message.answer('Вы ещё не подключили личный кабинет. Используйте /login email пароль.')

        return

    try:
        async with aiohttp.ClientSession() as session:
            token = await _ensure_logged_in(session, user_row)

            try:
                data = await get_station_status(session, token, machine_name)
            except PermissionError:
                token, stations = await lk_login(session, user_row['email'], user_row['password'])

                await db.set_bearer_token(max_user_id, token)

                _stations_cache[max_user_id] = stations

                data = await get_station_status(session, token, machine_name)

        await message.answer(format_status(data, machine_name))

    except Exception as ex:
        log.error('Sending station status failed for user %s: %s', max_user_id, ex)

        await message.answer(f'Ошибка при запросе: {ex}')

async def main():
    await db.init_db()

    asyncio.create_task(monitor_loop())

    await dp.start_polling(bot)


if __name__ == '__main__':
    asyncio.run(main())
