"""Kakao skill receiver. Default: dry run, no logistics writes."""
import asyncio
import datetime as dt
import hashlib
import hmac
import json
import logging
import os
import re
import time
import uuid
from urllib.parse import urlsplit

import httpx
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from pydantic import BaseModel, Field

import dialog
import photo
from backend import Backend, ConfigError, client
from contract import build_order
from orders import KST, OrderError, extract
from storage import MemoryStore, Store

app = FastAPI(title='Kakao Order Receiver', docs_url=None, redoc_url=None, openapi_url=None)
logger = logging.getLogger('receiver')
store = Store()
memory = MemoryStore()
NOT_ORDER_REPLY = '장유매장으로 문의하세요'
PHOTO_FAILED = '사진 속 주문을 읽지 못했습니다. 주문 내용을 글로 보내 주시거나 장유매장으로 문의하세요.'
CALLBACK_HOSTS = ('kakao.com',)
FAST_REPLY_SECONDS = 3.0
TIMEOUT_REPLY = '처리 시간이 초과되었습니다. 확정 중이었다면 같은 확정 버튼으로 결과를 확인해 주세요. 새 주문으로 다시 입력하지 마세요.'
LOOKUP_TTL = 300  # Catalog and church lists change rarely; refetching them each message is too slow.
lookups = {}  # name -> (fetched_at, rows), per server instance
# Without a Kakao callback URL, slow work (photo reading, slow backend steps) keeps running after the reply
# and the user fetches the answer with the [결과 확인] button.
CHECK = '결과 확인'
CHECK_BUTTON = [(CHECK, CHECK)]
WORK_SECONDS = 120  # Careful photo reading can take ~30 s or more.
DEFERRED_TTL = 600
PHOTO_READING = '사진 속 주문을 읽고 있어요. 30초쯤 뒤에 [결과 확인]을 눌러 주세요.'
PHOTO_INCOMPLETE = '상품과 수량을 확실히 읽지 못했습니다. 위 내용을 고쳐서 주문을 글로 보내 주세요.\n' + dialog.EXAMPLE
PHOTO_SPLIT = '받는 곳이 여러 곳이면 한 곳씩 나눠서 주문을 글로 보내 주세요.'
PHOTO_UNSURE = '(? 는 읽지 못한 글자입니다. 틀린 곳이 있으면 확정하지 말고 주문 내용을 글로 다시 보내 주세요.)\n'
CHECKING = '확인하고 있어요. 잠시 뒤 [결과 확인]을 눌러 주세요.'
STILL_WORKING = '아직 확인하고 있어요. 잠시 뒤 [결과 확인]을 다시 눌러 주세요.'
deferred = {}  # owner -> (started_at, task), per server instance


class User(BaseModel):
    id: str = Field(min_length=1, max_length=200)


class UserRequest(BaseModel):
    utterance: str = Field(min_length=1, max_length=4000)
    user: User
    params: dict = Field(default_factory=dict)  # params.media = {type: image, url} for photos.
    callbackUrl: str | None = None  # Present when the block has callback enabled (1 minute to answer).


class SkillRequest(BaseModel):
    userRequest: UserRequest


def reply(text, choices=None):
    template = {'outputs': [{'simpleText': {'text': text}}]}
    if choices:
        template['quickReplies'] = [{'label': label, 'action': 'message', 'messageText': message}
                                    for label, message in choices]
    return {'version': '2.0', 'template': template}


def dry_run():
    value = os.getenv('DRY_RUN', 'true').lower()
    if value not in ('true', 'false'):
        raise ValueError('DRY_RUN must be true or false')
    return value == 'true'


def storage():
    if os.getenv('RECEIVER_DATABASE_URL'):
        return store
    # TEST_MEMORY_STORE=true lets real orders run without a database during testing only:
    # drafts live in one serverless instance, so a confirm that lands elsewhere finds no draft.
    if dry_run() or os.getenv('TEST_MEMORY_STORE', '').lower() == 'true':
        return memory
    raise ValueError('Missing persistent database')


def authorize(request):
    secret = os.getenv('KAKAO_SKILL_SECRET', '')
    if len(secret) < 32:
        raise HTTPException(503, 'Configure KAKAO_SKILL_SECRET (32+ characters)')
    given = request.headers.get('X-Kakao-Skill-Key', '')
    if not hmac.compare_digest(given.encode(), secret.encode()):
        raise HTTPException(401, 'Unauthorized')


@app.get('/')
@app.get('/health')
async def health():
    return {'status': 'ok', 'service': 'kakao-order-receiver'}


def row_reply(row):
    if not row:
        return reply('진행 중인 주문이 없습니다. 주문 내용을 보내 주세요.\n' + dialog.EXAMPLE)
    identifier = row['id']
    status = row['status']
    if status == 'submitted':
        return reply(f"주문이 접수되었습니다.\n주문번호: {row['order_no']}\n{row['preview']}")
    if status == 'draft':
        if row.get('fresh') is False:
            return reply('확인 시간이 만료되었습니다. 취소 후 주문 내용을 다시 보내 주세요.',
                         [('주문 취소', '취소')])
        mode = '[테스트 모드] 확정해도 주문앱에는 보내지 않습니다.\n' if dry_run() else ''
        return reply(mode + '아래 내용을 확인하고 주문 확정을 눌러 주세요. 아직 접수되지 않았습니다.\n' + row['preview'],
                     # The live channel answers '주문 확정'/'주문 취소' itself before the chatbot sees them,
                     # so the buttons send words without '주문'.
                     [('주문 확정', '확정'), ('취소', '취소')])
    if status == 'cancelled':
        return reply('주문 초안이 취소되었습니다. 다시 주문 내용을 입력할 수 있습니다.')
    if status == 'rejected':
        return reply('주문 API가 요청을 거절했습니다. 담당자에게 문의해 주세요.')
    # The confirmation ID stays out of the chat; staff match it via the order memo 카카오접수:<id> and the log.
    return reply('접수 결과 확인이 필요합니다. 중복 접수를 막기 위해 재전송하지 않습니다. 담당자에게 실제 주문 목록 확인을 요청해 주세요.',
                 [('결과 확인', '결과 확인')])


class Context:
    """Backend lookups for dialog.py. Connects and logs in at most once, and only when needed."""
    def __init__(self, profile, today, cache):
        self.api, self.client, self.headers = Backend(), None, None
        self.profile, self.today, self.cache = profile, today, cache

    @property
    def http(self):
        if self.client is None:
            self.client = client()
        return self.client

    async def close(self):
        if self.client is not None:
            await self.client.aclose()

    async def auth(self):
        if self.headers is None:
            self.headers = await self.api.login(self.http, self.cache)
        return self.headers

    async def cached(self, name, fetch):
        hit = lookups.get(name)
        if hit and time.monotonic() - hit[0] < LOOKUP_TTL:
            return hit[1]
        rows = await fetch()
        lookups[name] = (time.monotonic(), rows)
        return rows

    async def catalog(self):
        return await self.cached('catalog', lambda: self.fetch_catalog())

    async def fetch_catalog(self):
        return await self.api.catalog(self.http, await self.auth())

    async def members(self, name):
        return await self.api.members(self.http, await self.auth(), name)

    async def churches(self):
        return await self.cached('churches', lambda: self.api.churches(self.http))

    async def partners(self, q):
        return await self.api.partners(self.http, await self.auth(), q)


async def confirm(st, owner, action, identifier):
    row = await st.get(identifier, owner)
    if not row:
        return row_reply(None)
    if action == '취소':
        await st.cancel(identifier, owner)
        return row_reply(await st.get(identifier, owner))
    if action == '조회' or row['status'] != 'draft' or not row.get('fresh', True):
        return row_reply(row)
    if dry_run():
        await st.cancel(identifier, owner)
        return reply('[테스트 모드] 주문앱에는 보내지 않았습니다.\n' + row['preview'])
    api = Backend()
    async with client() as http:
        headers = await api.login(http, st)  # Login failure occurs before the claim.
        claimed = await st.claim(identifier, owner)
        if not claimed:
            return row_reply(await st.get(identifier, owner))
        request = claimed['payload']['request']
        # From this point, any cancellation/error leaves status posting/unknown.
        # Never retry a possibly committed POST without backend idempotency support.
        try:
            response = await api.create(http, headers, request)
            if response.status_code in (200, 201):
                result = response.json()
                # Do not turn arbitrary 2xx/202 acknowledgments into order success.
                number = result.get('orderNumber') if isinstance(result, dict) else None
                owner_id = result.get('userId') if isinstance(result, dict) else None
                # A new orderer gets a member id the receiver could not know in advance.
                owner_ok = (type(owner_id) is int and owner_id > 0 if 'ordererProfile' in request
                            else owner_id == request['userId'])
                if (not isinstance(number, str) or not number.strip()
                        or type(result.get('id')) is not int or result['id'] <= 0 or not owner_ok):
                    raise ValueError('Unconfirmed order response')
                await st.finish(identifier, owner, 'submitted', number)
                claimed.update(status='submitted', order_no=number)
                return row_reply(claimed)
            if response.status_code == 401:
                await st.clear_token()
            status = 'rejected' if 400 <= response.status_code < 500 else 'unknown'
            logger.error('order_not_confirmed id=%s status=%s http=%s', identifier, status, response.status_code)
            await st.finish(identifier, owner, status)
            return row_reply({**claimed, 'status': status})
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error('order_not_confirmed id=%s status=unknown code=%s', identifier, error_code(exc))
            await st.finish(identifier, owner, 'unknown')
            return row_reply({**claimed, 'status': 'unknown'})


async def process(body):
    return await process_text(body.userRequest.utterance.strip(), body.userRequest.user.id)


async def process_photo(url, owner):
    """Handwritten order photo -> order text -> the same order flow (preview + 주문 확정 button)."""
    try:
        text = await photo.transcribe(url, await product_names())
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        # Claude API errors carry a short reason (bad request, billing, ...) and no secrets or image data.
        detail = getattr(exc, 'message', '') if isinstance(exc, photo.anthropic.APIStatusError) else ''
        logger.error('photo_failure code=%s %s', type(exc).__name__, str(detail)[:300])
        return reply(PHOTO_FAILED)
    if text == photo.NOT_ORDER:
        return reply(NOT_ORDER_REPLY)
    if len(text) > 4000:
        return reply(PHOTO_FAILED)
    try:
        result = await process_text(text, owner)
    except OrderError as exc:
        # Read, but not a valid single order (e.g. two recipients on one note): show what was read and why.
        logger.info('photo_unparsed reason=%s', exc)
        return reply(f'사진에서 읽은 주문:\n{text}\n\n{exc}\n{PHOTO_SPLIT}')
    outputs = result['template']['outputs']
    if outputs[0]['simpleText']['text'] == NOT_ORDER_REPLY:
        # The photo was an order but no product with a quantity could be read from it.
        outputs[0]['simpleText']['text'] = PHOTO_INCOMPLETE
    unsure = PHOTO_UNSURE if '?' in text else ''
    outputs[0]['simpleText']['text'] = f"사진에서 읽은 주문:\n{text}\n{unsure}\n" + outputs[0]['simpleText']['text']
    return result


async def product_names():
    """Catalog product names for the photo reader; reading still works without them."""
    ctx = None
    try:
        ctx = Context(None, dt.datetime.now(KST).date(), storage())
        return [p['productName'] for p in await ctx.catalog() if p.get('productName')]
    except Exception as exc:
        logger.error('photo_catalog_failure code=%s', error_code(exc))
        return []
    finally:
        if ctx is not None:
            await ctx.close()


async def answer_photo_later(url, owner, callback_url):
    """Runs after the useCallback reply; posts the real answer to Kakao's callback URL."""
    try:
        async with asyncio.timeout(WORK_SECONDS):  # The callback URL stays valid for 5 minutes.
            result = await process_photo(url, owner)
    except Exception as exc:
        logger.error('photo_failure code=%s', error_code(exc))
        result = reply(PHOTO_FAILED)
    try:
        async with client() as http:
            (await http.post(callback_url, json=result, timeout=5)).raise_for_status()
    except Exception as exc:
        logger.error('callback_failure code=%s', error_code(exc))


async def process_text(text, owner):
    if text == '연결확인':
        return reply('카카오 → Python 서버 연결 성공.\n모드: ' + ('테스트(주문 저장 안 함)' if dry_run() else '실제 주문'))
    if text == '내 연결코드':
        return reply('담당자에게 아래 연결코드를 전달해 주세요.\n' + owner)
    st = storage()
    cmd = re.fullmatch(r'(확정|취소|조회) ([0-9a-f]{32})', text)  # Buttons sent before IDs were hidden.
    if cmd:
        return await confirm(st, owner, *cmd.groups())
    if text in ('확정', '주문 확정', '결과 확인'):
        latest = await st.latest(owner)
        if not latest:
            return row_reply(None)
        return await confirm(st, owner, '조회' if text == '결과 확인' else '확정', latest['id'])
    if text in ('주문자 변경', '내 정보 삭제'):
        await st.clear_profile(owner)
        await st.clear_session(owner)
        return reply('저장된 주문자 정보를 지웠습니다. 다음 주문 때 다시 여쭤볼게요.')
    if text in dialog.CANCEL_WORDS:
        await st.clear_session(owner)
        latest = await st.latest(owner)
        if latest and latest['status'] == 'draft':
            return await confirm(st, owner, '취소', latest['id'])
        return reply('주문 입력을 취소했습니다. 새 주문 내용을 보내 주세요.\n' + dialog.EXAMPLE)
    today = dt.datetime.now(KST).date()
    s = await st.session(owner)
    try:
        found = extract(text, today)
    except OrderError:
        if s is None:
            raise
        found = None  # A reply to a question need not parse as an order.
    if s and found and found['items'] and found.get('date'):
        s = None  # A complete new order replaces the one in progress.
    ctx = Context(await st.profile(owner), today, st)
    try:
        problem = ''
        if s is None:
            if not dialog.is_order_like(found):
                # Receipts, inquiries, photos and other non-order messages: staff handle them by phone.
                return reply(NOT_ORDER_REPLY)
            s = dialog.new_state(found)
        else:
            try:
                await dialog.answer(s, text, ctx)
            except OrderError as exc:
                problem = str(exc) + '\n\n'
        question = await dialog.next_question(s, ctx)
        if question:
            await st.save_session(owner, s)
            return reply(problem + question.text, question.choices)
        await ctx.auth()
        payload, preview = build_order(s, ctx.api.admin_id, today)
    finally:
        await ctx.close()
    identifier = uuid.uuid4().hex
    payload['extraNote'] = '카카오접수:' + identifier
    canonical = {'owner': owner, 'phone': s['orderer']['phone'], 'date': s['date'], 'company': s['company'],
                 'kind': s['kind'], 'items': sorted((i['productName'], i['quantity']) for i in payload['items'])}
    fingerprint = hashlib.sha256(json.dumps(canonical, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    if s.get('save_profile'):
        await st.save_profile(owner, s['orderer']['name'], s['orderer']['phone'])
    row = await st.draft(owner, fingerprint, {'request': payload}, preview, identifier)
    await st.clear_session(owner)
    return row_reply(row)


@app.post('/kakao/order')
async def receive(request: Request, background: BackgroundTasks):
    authorize(request)
    try:
        # Count actual streamed bytes, including requests without Content-Length.
        raw = bytearray()
        async with asyncio.timeout(1):
            async for chunk in request.stream():
                raw.extend(chunk)
                if len(raw) > 32768:
                    raise HTTPException(413, 'Request too large')
        body = SkillRequest.model_validate_json(raw)
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(400, 'Invalid Kakao skill payload') from None
    user_request = body.userRequest
    url = photo.image_url(user_request.utterance, user_request.params)
    # Host only: the callback path carries a one-time token.
    try:
        callback_host = urlsplit(user_request.callbackUrl or '').hostname
    except ValueError:
        callback_host = 'invalid'
    logger.info('skill_request kind=%s callback_host=%s', 'photo' if url else 'text', callback_host or 'none')
    owner = user_request.user.id
    prune_deferred()
    if owner in deferred:
        started, task = deferred[owner]
        if user_request.utterance.strip() == CHECK:
            return await deferred_result(owner, task)
        if not task.done():
            # One message at a time: a second one would race the first over the same order in progress.
            return reply(STILL_WORKING, CHECK_BUTTON)
        deferred.pop(owner)  # An unread answer is superseded by the new message.
    callback = user_request.callbackUrl
    if not (callback and photo.allowed(callback, CALLBACK_HOSTS)):
        callback = None
    if url:
        if not photo.configured():
            return reply(NOT_ORDER_REPLY)
        if callback:
            # Reading a photo takes longer than Kakao's 5 s limit: answer now, post the result later.
            background.add_task(answer_photo_later, url, owner, callback)
            return {'version': '2.0', 'useCallback': True, 'data': {'text': '사진 속 주문을 읽고 있어요. 잠시만 기다려 주세요.'}}
        defer(owner, asyncio.create_task(bounded(process_photo(url, owner), PHOTO_FAILED)), background)
        return reply(PHOTO_READING, CHECK_BUTTON)
    if not callback:
        # No callback URL (the live channel sends none): answer within 3 s if possible, otherwise keep
        # working and let the user fetch the answer with [결과 확인]. The task is never cancelled early.
        task = asyncio.create_task(bounded(answer(body), TIMEOUT_REPLY))
        done, _ = await asyncio.wait({task}, timeout=FAST_REPLY_SECONDS)
        if task in done:
            return task.result()
        defer(owner, task, background)
        return reply(CHECKING, CHECK_BUTTON)
    # Backend lookups can exceed Kakao's 5 s limit. Answer within 3 s if possible; otherwise say
    # "checking" now and post the real answer to the callback URL. The task is never cancelled
    # early, so an order POST that is under way is not cut off.
    task = asyncio.create_task(answer(body))
    done, _ = await asyncio.wait({task}, timeout=FAST_REPLY_SECONDS)
    if task in done:
        return task.result()
    background.add_task(answer_later, task, callback)
    return {'version': '2.0', 'useCallback': True, 'data': {'text': '확인하고 있어요. 잠시만 기다려 주세요.'}}


async def bounded(work, fallback):
    """Background work that always ends, within WORK_SECONDS, in a chat reply."""
    try:
        async with asyncio.timeout(WORK_SECONDS):
            return await work
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.error('deferred_failure code=%s', error_code(exc))
        return reply(fallback)


def defer(owner, task, background):
    deferred[owner] = (time.monotonic(), task)
    # Awaiting the task in a background task keeps the serverless function alive until it finishes.
    background.add_task(finish_deferred, task)


async def finish_deferred(task):
    await asyncio.wait({task})


async def deferred_result(owner, task):
    if not task.done():
        await wait_briefly(task)
        if not task.done():
            return reply(STILL_WORKING, CHECK_BUTTON)
    deferred.pop(owner, None)
    return reply(TIMEOUT_REPLY) if task.cancelled() else task.result()


async def wait_briefly(task):
    await asyncio.wait({task}, timeout=FAST_REPLY_SECONDS)


def prune_deferred():
    now = time.monotonic()
    for owner, (started, task) in list(deferred.items()):
        if task.done() and now - started > DEFERRED_TTL:
            del deferred[owner]


async def answer_later(task, callback_url):
    try:
        async with asyncio.timeout(50):
            result = await task
    except TimeoutError:
        result = reply(TIMEOUT_REPLY)
    except Exception as exc:
        logger.error('receiver_failure code=%s', error_code(exc))
        result = reply(TIMEOUT_REPLY)
    try:
        async with client() as http:
            (await http.post(callback_url, json=result, timeout=5)).raise_for_status()
    except Exception as exc:
        logger.error('callback_failure code=%s', error_code(exc))


async def answer(body):
    """process() with every failure turned into a chat reply (timeouts are left to the caller)."""
    try:
        return await process(body)
    except OrderError as exc:
        return reply(str(exc))
    except Exception as exc:
        # Do not log access tokens, customer addresses, request bodies or database URLs.
        code = error_code(exc)
        logger.error('receiver_failure code=%s', code)
        if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 401:
            await forget_token()
        return reply('처리 중 오류가 발생했습니다. 접수 완료로 처리하지 않았습니다. 확정 중이었다면 담당자에게 실제 주문 목록 확인을 요청해 주세요.'
                     f'\n(오류 코드: {code})')


async def forget_token():
    """A rejected cached token (e.g. rotated JWT secret) must not be reused; the next message logs in."""
    try:
        await storage().clear_token()
    except Exception:
        logger.error('receiver_failure code=token_clear')


def error_code(exc):
    """Short, secret-free cause shown to the user so failures can be diagnosed without server logs."""
    if isinstance(exc, ConfigError):
        return f'설정 오류: {exc}'
    if isinstance(exc, httpx.HTTPStatusError):
        return f'{type(exc).__name__} {exc.response.status_code} {exc.request.url.path}'
    if isinstance(exc, httpx.RequestError):
        try:
            return f'{type(exc).__name__} {exc.request.url.path}'
        except RuntimeError:  # No request attached.
            pass
    return type(exc).__name__
