import json
import os
import re
import hashlib
from html import escape
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

URL = 'http://ystug.co.kr/sub07/sub03_01.php'
STATE = Path('state.json')
KST = ZoneInfo('Asia/Seoul')
TUG_NAME = '서65'
DEDUP_SECONDS = 1800

FIELDS = [
    '선박명', '총톤수', '흘수', '요청일시',
    '시작점', '종료점', 'Work', 'B', 'B/T', '배정예선'
]

CHANGE_FIELDS = [
    '요청일시', '시작점', '종료점', 'Work', 'B', 'B/T'
]

TUG = re.compile(r'(?<![가-힣A-Za-z0-9])서\s*65(?![가-힣A-Za-z0-9])')

WORK_BOLD = re.compile(
    r'(?<![A-Za-z0-9])(?:DE|BE|SFT|WAT|ESC)(?![A-Za-z0-9])',
    re.IGNORECASE
)

BUTTONS = {
    'se65_today': 'today',
    'se65_tomorrow': 'tomorrow',
    'se65_all': 'all'
}

COMMANDS = {
    '📋 오늘배정': 'today',
    '📅 내일배정': 'tomorrow',
    '📑 전체배정': 'all',
    '/오늘배정': 'today',
    '/현재배정': 'today',
    '/내일배정': 'tomorrow',
    '/전체배정': 'all'
}

INLINE_KEYBOARD = {
    'inline_keyboard': [[
        {'text': '📋 오늘배정', 'callback_data': 'se65_today'},
        {'text': '📅 내일배정', 'callback_data': 'se65_tomorrow'},
        {'text': '📑 전체배정', 'callback_data': 'se65_all'}
    ]]
}


def parse_rows(html, day):
    soup = BeautifulSoup(html, 'html.parser')
    table = soup.select_one('table.wover_table')

    if table is None:
        raise RuntimeError('배정표를 찾지 못했습니다.')

    headings = [
        x.get_text(' ', strip=True)
        for x in table.select('thead th')
    ]

    if not all(x in headings for x in FIELDS):
        raise RuntimeError(f'배정표 열 구성이 변경되었습니다: {headings}')

    grouped = defaultdict(list)

    for tr in table.select('tbody tr'):
        cells = [
            x.get_text(' ', strip=True)
            for x in tr.find_all('td', recursive=False)
        ]

        if len(cells) != len(headings):
            continue

        row = dict(zip(headings, cells))

        try:
            req = datetime.strptime(
                row['요청일시'], '%Y/%m/%d %H:%M'
            )
        except ValueError:
            continue

        if req.strftime('%Y%m%d') != day:
            continue

        row = {k: row.get(k, '') for k in FIELDS}

        key = '|'.join(
            row[k] for k in [
                '선박명', '요청일시', '시작점', '종료점'
            ]
        )

        grouped[key].append(row)

    rows = {}

    for key, entries in grouped.items():
        ordered = sorted(
            entries,
            key=lambda r: json.dumps(
                r, ensure_ascii=False, sort_keys=True
            )
        )

        for i, row in enumerate(ordered):
            rows[f'{key}|#{i+1}'] = row

    if not rows:
        raise RuntimeError(
            f'{day}: 해당 날짜의 행이 없습니다. 오탐 방지를 위해 중단합니다.'
        )

    return rows


def fetch_rows(day):
    response = requests.post(
        URL,
        data={
            'p_dt_req': day,
            'p_txt_ship': '',
            'p_nm_bizarea': '',
            'p_nm_tugboat': ''
        },
        headers={
            'User-Agent': 'Mozilla/5.0',
            'Referer': URL
        },
        timeout=30
    )

    response.raise_for_status()
    encoding = response.apparent_encoding

    response.encoding = (
        encoding if encoding.lower() != 'ascii'
        else 'utf-8'
    )

    return parse_rows(response.text, day)


def norm(value):
    return ' '.join(str(value or '').upper().split())


def ship(row):
    return norm(row['선박명'])


def tug_names(row):
    if not row:
        return []

    return [
        re.sub(r'\s+', '', x)
        for x in re.split(
            r'[,，、/;\n]+', row.get('배정예선', '')
        )
        if x.strip()
    ]


def assigned(row):
    return bool(row and TUG.search(row.get('배정예선', '')))


def request_time(row):
    try:
        return datetime.strptime(
            row['요청일시'], '%Y/%m/%d %H:%M'
        ).replace(tzinfo=KST)

    except (KeyError, ValueError, TypeError):
        return None


def eligible(row, now):
    req = request_time(row)

    return bool(
        req
        and now.date() <= req.date()
        <= (now + timedelta(days=1)).date()
        and now < req + timedelta(hours=3)
    )


def match_rows(old_rows, new_rows):
    old_remaining = dict(old_rows)
    new_remaining = dict(new_rows)
    pairs = []

    def pair_by(signature, identical=False, compatible=None):
        a = defaultdict(list)
        b = defaultdict(list)

        for k, row in old_remaining.items():
            a[signature(row)].append(k)

        for k, row in new_remaining.items():
            b[signature(row)].append(k)

        for key in sorted(a.keys() & b.keys()):
            oks = a[key]
            nks = b[key]

            if identical:
                selected = zip(oks, nks)

            elif len(oks) == len(nks) == 1:
                if compatible and not compatible(
                    old_remaining[oks[0]],
                    new_remaining[nks[0]]
                ):
                    continue

                selected = zip(oks, nks)

            else:
                continue

            for ok, nk in selected:
                pairs.append((
                    old_remaining.pop(ok),
                    new_remaining.pop(nk)
                ))

    def opposite(a, b):
        return {
            norm(a.get('Work')),
            norm(b.get('Work'))
        } == {'BE', 'DE'}

    # 1. 모든 내용이 동일한 작업
    pair_by(
        lambda r: tuple(r.get(k, '') for k in FIELDS),
        identical=True
    )

    # 2. 선박명, 시간, 작업구간이 동일한 작업
    pair_by(
        lambda r: (
            ship(r),
            r['요청일시'],
            norm(r['시작점']),
            norm(r['종료점'])
        )
    )

    # 3. 날짜와 시간이 바뀐 동일 작업
    pair_by(
        lambda r: (
            ship(r),
            norm(r['시작점']),
            norm(r['종료점']),
            norm(r['Work'])
        )
    )

    # 4. 동일 구간의 작업 변경
    pair_by(
        lambda r: (
            ship(r),
            norm(r['시작점']),
            norm(r['종료점'])
        ),
        compatible=lambda a, b: not opposite(a, b)
    )

    # 5. 작업구간 일부 변경
    pair_by(
        lambda r: (
            ship(r),
            norm(r['Work'])
        ),
        compatible=lambda a, b: (
            bool(norm(a.get('Work')))
            and (
                a['요청일시'] == b['요청일시']
                or (
                    bool(norm(a['시작점']))
                    and norm(a['시작점']) == norm(b['시작점'])
                )
                or (
                    bool(norm(a['종료점']))
                    and norm(a['종료점']) == norm(b['종료점'])
                )
            )
        )
    )

    old_names = defaultdict(list)
    new_names = defaultdict(list)

    for k, row in old_remaining.items():
        old_names[ship(row)].append(k)

    for k, row in new_remaining.items():
        new_names[ship(row)].append(k)

    for name in sorted(old_names.keys() | new_names.keys()):
        oks = old_names.get(name, [])
        nks = new_names.get(name, [])

        if oks and nks and (len(oks) > 1 or len(nks) > 1):
            print(f'주의: {name} 동일 선박 복수 작업 매칭 불명확. 알림 보류')
            continue

        pairs.extend((old_remaining[k], None) for k in oks)
        pairs.extend((None, new_remaining[k]) for k in nks)

    return pairs


def tug_changes(old, new):
    before = tug_names(old)
    after = tug_names(new)

    if Counter(before) == Counter(after):
        return None

    before_text = ', '.join(before) if before else '미배정'
    after_text = ', '.join(after) if after else '미배정'

    return f'🔄 예선 변경: {before_text} → {after_text}'


def event_key(kind, old, new):
    def signature(row):
        if row is None:
            return None

        return (
            [ship(row)]
            + [norm(row.get(k)) for k in CHANGE_FIELDS]
            + [sorted(tug_names(row))]
        )

    raw = json.dumps(
        [kind, signature(old), signature(new)],
        ensure_ascii=False,
        separators=(',', ':')
    )

    return hashlib.sha256(raw.encode('utf-8')).hexdigest()


def events(previous_by_day, current_by_day, now):
    known = previous_by_day.keys() & current_by_day.keys()

    if not known:
        return []

    old_flat = {
        f'{day}|{k}': row
        for day in known
        for k, row in previous_by_day[day].items()
    }

    new_flat = {
        f'{day}|{k}': row
        for day, rows in current_by_day.items()
        for k, row in rows.items()
    }

    result = []

    for old, new in match_rows(old_flat, new_flat):

        # 자정 이후 새로운 날짜의 최초 조회는 기준 데이터로 저장
        if old is None and new is not None:
            req = request_time(new)

            if not req or req.strftime('%Y%m%d') not in known:
                continue

        was = assigned(old)
        is_now = assigned(new)
        kind = None

        if not was and is_now:
            kind = '신규배정'

        elif was and new is None:
            kind = '작업취소'

        elif was and not is_now:
            kind = '배정취소'

        elif was and is_now:
            if old['요청일시'] != new['요청일시']:
                kind = '시간변경'

            elif (
                any(
                    old.get(k) != new.get(k)
                    for k in CHANGE_FIELDS
                )
                or tug_changes(old, new)
            ):
                kind = '작업변경'

        if kind and eligible(new or old, now):
            result.append((kind, old, new))

    return result


def work_html(value):
    value = str(value)
    parts = []
    pos = 0

    for match in WORK_BOLD.finditer(value):
        parts.append(escape(value[pos:match.start()]))
        parts.append(f'<b>{escape(match.group())}</b>')
        pos = match.end()

    parts.append(escape(value[pos:]))

    return ''.join(parts)


def describe(row, html_mode=False):
    if not html_mode:
        return (
            f"{row['선박명']} | {row['총톤수']}톤 | 흘수 {row['흘수']}\n"
            f"요청일시 {row['요청일시']}\n"
            f"작업구간 {row['시작점']} → {row['종료점']}\n"
            f"Work {row['Work']} | B {row['B']} | B/T {row['B/T']}\n"
            f"배정예선 {row['배정예선']}"
        )

    e = escape

    return (
        f"<b>{e(row['선박명'])}</b> | {e(row['총톤수'])}톤 | 흘수 {e(row['흘수'])}\n"
        f"<b>요청일시</b> {e(row['요청일시'])}\n"
        f"<b>작업구간</b> {e(row['시작점'])} → {e(row['종료점'])}\n"
        f"Work {work_html(row['Work'])} | B {e(row['B'])} | B/T {e(row['B/T'])}\n"
        f"<b>배정예선</b> {e(row['배정예선'])}"
    )


def telegram_api(token, method, data):
    response = requests.post(
        f'https://api.telegram.org/bot{token}/{method}',
        json=data,
        timeout=20
    )

    if not response.ok:
        try:
            detail = response.json().get('description', '')
        except ValueError:
            detail = ''

        raise RuntimeError(
            f'텔레그램 {method} 실패 (HTTP {response.status_code}): {detail}'
        )

    payload = response.json()

    if not payload.get('ok'):
        raise RuntimeError(
            f'텔레그램 {method} 실패: {payload.get("description", "")}'
        )

    return payload.get('result')


def telegram_send(token, chat_id, text, buttons=False, html_mode=False):
    data = {
        'chat_id': chat_id,
        'text': text
    }

    if buttons:
        data['reply_markup'] = INLINE_KEYBOARD

    if html_mode:
        data['parse_mode'] = 'HTML'

    return telegram_api(token, 'sendMessage', data)


def answer_callback(token, callback_id):
    return telegram_api(
        token,
        'answerCallbackQuery',
        {'callback_query_id': callback_id}
    )


def send(token, chat_id, kind, row, old=None, new=None):
    icon = {
        '신규배정': '🟢',
        '작업변경': '🔵',
        '시간변경': '🔵',
        '배정취소': '🟠',
        '작업취소': '🔴'
    }[kind]

    lines = [
        f'{icon} <b>[{kind}]</b> {TUG_NAME}',
        describe(row, html_mode=True)
    ]

    if kind == '작업취소':
        lines.append('❌ 작업 자체가 배정표에서 삭제됨')

    if old and new:
        for field in CHANGE_FIELDS:
            if old.get(field, '') != new.get(field, ''):
                label = (
                    '🕒 시간 변경'
                    if field == '요청일시'
                    else f'✏️ {field} 변경'
                )

                before = escape(old.get(field) or '-')
                after = escape(new.get(field) or '-')

                lines.append(
                    f'<b>{escape(label)}:</b> {before} → {after}'
                )

        changes = tug_changes(old, new)

        if changes and (kind != '신규배정' or tug_names(old)):
            prefix, remainder = changes.split(': ', 1)

            lines.append(
                f'<b>{escape(prefix)}:</b> {escape(remainder)}'
            )

    telegram_send(
        token,
        chat_id,
        '\n'.join(lines),
        html_mode=True
    )


def read_state():
    if not STATE.exists():
        return {}, {}, None

    previous = json.loads(
        STATE.read_text(encoding='utf-8')
    )

    if not isinstance(previous, dict):
        return {}, {}, None

    days_data = previous.get('days')

    if isinstance(days_data, dict):
        previous_by_day = {
            day: rows
            for day, rows in days_data.items()
            if isinstance(rows, dict)
        }

    elif (
        isinstance(previous.get('rows'), dict)
        and isinstance(previous.get('day'), str)
    ):
        previous_by_day = {
            previous['day']: previous['rows']
        }

    else:
        previous_by_day = {}

    offset = previous.get('telegram_offset')

    if not isinstance(offset, int) or offset < 0:
        offset = None

    return previous, previous_by_day, offset


def get_updates(token, offset):
    params = {
        'timeout': 0,
        'limit': 100,
        'allowed_updates': json.dumps([
            'message', 'callback_query'
        ])
    }

    if offset is not None:
        params['offset'] = offset

    response = requests.get(
        f'https://api.telegram.org/bot{token}/getUpdates',
        params=params,
        timeout=20
    )

    response.raise_for_status()
    payload = response.json()

    if not payload.get('ok'):
        raise RuntimeError(
            f'텔레그램 명령어 조회 실패: {payload.get("description", "")}'
        )

    return payload.get('result', [])


def command_reply(mode, current_by_day, now):
    today = now.strftime('%Y%m%d')
    tomorrow = (now + timedelta(days=1)).strftime('%Y%m%d')

    target_days = (
        [today] if mode == 'today'
        else [tomorrow] if mode == 'tomorrow'
        else [today, tomorrow]
    )

    selected = []

    for day in target_days:
        for row in current_by_day.get(day, {}).values():
            req = request_time(row)

            if assigned(row) and req:
                selected.append((req, row))

    selected.sort(
        key=lambda item: (item[0], item[1]['선박명'])
    )

    title = {
        'today': '오늘 배정 전체',
        'tomorrow': '내일 배정',
        'all': '오늘·내일 배정 전체'
    }[mode]

    header = (
        f'🚢 {TUG_NAME} {title}\n'
        f'조회시각: {now:%Y/%m/%d %H:%M} (KST)\n'
        f'총 {len(selected)}건'
    )

    if not selected:
        return [
            header + '\n현재 조건에 해당하는 배정 작업이 없습니다.'
        ]

    messages = []
    buf = header

    for index, (_, row) in enumerate(selected, 1):
        entry = f'\n\n[{index}] {describe(row)}'

        if len(buf) + len(entry) > 3500:
            messages.append(buf)
            buf = f'🚢 {TUG_NAME} {title} (계속)\n{entry.lstrip()}'

        else:
            buf += entry

    messages.append(buf)

    return messages


def process_commands(token, chat_id, current_by_day, now, offset):
    updates = get_updates(token, offset)
    new_offset = offset
    replied_modes = set()
    new_members_joined = False

    for update in updates:
        update_id = update.get('update_id')

        if not isinstance(update_id, int):
            continue

        callback = update.get('callback_query')

        if callback:
            callback_chat = (
                (callback.get('message') or {})
                .get('chat', {})
                .get('id')
            )

            mode = BUTTONS.get(callback.get('data'))

            if str(callback_chat) == str(chat_id) and mode:
                try:
                    answer_callback(token, callback['id'])

                except RuntimeError as exc:
                    print(f'버튼 응답 확인 지연: {exc}')

                if mode not in replied_modes:
                    for reply in command_reply(
                        mode, current_by_day, now
                    ):
                        telegram_send(token, chat_id, reply)

                    replied_modes.add(mode)
                    print(f'인라인 버튼 처리: {mode}')

                else:
                    print(f'중복 버튼 요청 생략: {mode}')

        else:
            message = update.get('message') or {}
            msg_text = (message.get('text') or '').strip()

            command = (
                msg_text if msg_text in COMMANDS
                else (
                    msg_text.split(maxsplit=1)[0].split('@', 1)[0]
                    if msg_text else ''
                )
            )

            message_chat = message.get('chat', {}).get('id')

            if (
                str(message_chat) == str(chat_id)
                and message.get('new_chat_members')
            ):
                new_members_joined = True

            if str(message_chat) == str(chat_id) and command in COMMANDS:
                mode = COMMANDS[command]

                if mode not in replied_modes:
                    for reply in command_reply(
                        mode, current_by_day, now
                    ):
                        telegram_send(token, chat_id, reply)

                    replied_modes.add(mode)
                    print(f'텔레그램 명령어 처리: {command}')

                else:
                    print(f'중복 명령어 생략: {command}')

        new_offset = update_id + 1

    if new_members_joined:
        telegram_send(
            token,
            chat_id,
            '🚢 서65 배정 조회 안내\n'
            '새로 입장하신 분은 아래 버튼으로 오늘·내일 배정을 확인하세요.\n'
            '※ 조회 결과는 다음 자동 실행 때 도착할 수 있습니다.',
            buttons=True
        )

        print('신규 참여자 입장: 인라인 조회 버튼 안내 1회 전송')

    return new_offset


def save_state(
    days,
    offset,
    keyboard_ready,
    keyboard_chat_id,
    keyboard_mode,
    recent_alerts
):
    payload = {
        'days': days,
        'keyboard_ready': keyboard_ready,
        'keyboard_chat_id': keyboard_chat_id,
        'keyboard_mode': keyboard_mode,
        'recent_alerts': recent_alerts
    }

    if offset is not None:
        payload['telegram_offset'] = offset

    temp = STATE.with_suffix('.json.tmp')

    temp.write_text(
        json.dumps(
            payload,
            ensure_ascii=False,
            indent=2
        ),
        encoding='utf-8'
    )

    temp.replace(STATE)


def main():
    now = datetime.now(KST)

    days = [
        now.strftime('%Y%m%d'),
        (now + timedelta(days=1)).strftime('%Y%m%d')
    ]

    token = os.getenv('TELEGRAM_BOT_TOKEN')
    chat_id = os.getenv('TELEGRAM_CHAT_ID')

    if not token or not chat_id:
        raise RuntimeError(
            'GitHub Secrets에 TELEGRAM_BOT_TOKEN과 TELEGRAM_CHAT_ID가 필요합니다.'
        )

    current_by_day = {
        day: fetch_rows(day)
        for day in days
    }

    previous_state, previous_by_day, offset = read_state()

    keyboard_ready = previous_state.get('keyboard_ready') is True
    keyboard_chat_id = previous_state.get('keyboard_chat_id')
    keyboard_mode = previous_state.get('keyboard_mode')

    recent = previous_state.get('recent_alerts', {})

    if not isinstance(recent, dict):
        recent = {}

    stamp = now.timestamp()

    # 최근 30분간 발송 기록만 유지
    recent = {
        key: value
        for key, value in recent.items()
        if isinstance(value, (int, float))
        and 0 <= stamp - value < DEDUP_SECONDS
    }

    counts = {
        '신규배정': 0,
        '시간변경': 0,
        '작업변경': 0,
        '배정취소': 0,
        '작업취소': 0,
        '중복방지': 0
    }

    # 오늘과 내일의 배정표를 통합 비교
    for kind, old, new in events(
        previous_by_day,
        current_by_day,
        now
    ):
        key = event_key(kind, old, new)

        if key in recent:
            counts['중복방지'] += 1

            print(
                f'중복 알림 방지: {kind} {(new or old)["선박명"]}'
            )

            continue

        send(token, chat_id, kind, new or old, old, new)

        recent[key] = datetime.now(KST).timestamp()
        counts[kind] += 1

        # 후속 전송 실패에 대비하여 발송 기록 우선 저장
        save_state(
            previous_by_day,
            offset,
            keyboard_ready,
            keyboard_chat_id,
            keyboard_mode,
            recent
        )

    for day, rows in current_by_day.items():
        print(f'{day}: 요청일시 기준 {len(rows)}건')

    print(f'오늘·내일 통합 비교 / 알림 {counts}')

    # 전체 배정 비교 완료 후 최신 배정표 저장
    save_state(
        current_by_day,
        offset,
        keyboard_ready,
        keyboard_chat_id,
        keyboard_mode,
        recent
    )

    if (
        not keyboard_ready
        or str(keyboard_chat_id) != str(chat_id)
        or keyboard_mode != 'inline'
    ):
        telegram_api(
            token,
            'sendMessage',
            {
                'chat_id': chat_id,
                'text': '서65 조회 버튼을 인라인 방식으로 전환합니다.',
                'reply_markup': {'remove_keyboard': True}
            }
        )

        telegram_send(
            token,
            chat_id,
            '🚢 서65 배정 조회 버튼입니다. 아래 버튼을 눌러 조회하세요.\n'
            '※ 조회 결과는 다음 자동 실행 때(최대 약 5분) 도착합니다.',
            buttons=True
        )

        keyboard_ready = True
        keyboard_chat_id = str(chat_id)
        keyboard_mode = 'inline'

        save_state(
            current_by_day,
            offset,
            keyboard_ready,
            keyboard_chat_id,
            keyboard_mode,
            recent
        )

    new_offset = process_commands(
        token,
        chat_id,
        current_by_day,
        now,
        offset
    )

    save_state(
        current_by_day,
        new_offset,
        keyboard_ready,
        keyboard_chat_id,
        keyboard_mode,
        recent
    )


if __name__ == '__main__':
    main()
