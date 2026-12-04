import asyncio
import base64
import datetime as dt
import json
import sys
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

import main
from contract import match_products, search_churches
from orders import OrderError, extract, parse_time
from storage import MemoryStore

SECRET = 'test-only-secret-' * 4
CLIENT = TestClient(main.app)
HEADERS = {'X-Kakao-Skill-Key': SECRET}
ORDER = '2099-11-10, 1급진간장 1.8L 10박스, 청운초등학교'

CATALOG = [
    {'code': 'A', 'productName': '* 1급진간장 1.8L(박스)', 'wholesalePrice': 15000, 'category': '일반품'},
    {'code': 'B', 'productName': '* 1급진간장 1.8L(개)', 'wholesalePrice': 2500, 'category': '일반품'},
    {'code': 'C', 'productName': '* 진간장 360mL(박스)', 'wholesalePrice': 12000, 'category': '일반품'},
    {'code': 'D', 'productName': '* 양조진간장 360mL(박스)', 'wholesalePrice': 13000, 'category': '일반품'},
    {'code': 'E', 'productName': '명절 선물세트 1호(박스)', 'wholesalePrice': 30000, 'category': '선물세트'},
]
CHURCHES = [{'id': 3, 'name': '서대문남', 'region': '서울', 'branchCode': '7'},
            {'id': 4, 'name': '서대문북', 'region': '서울', 'branchCode': '8'},
            {'id': 5, 'name': '원주', 'region': '강원', 'branchCode': '5'}]
MEMBER = {'id': 55, 'fullname': '이용식', 'phone': '010-2778-1400', 'memberType': 'GWANJANG',
          'churchId': 3, 'churchName': '서대문남'}
# A member without a 중앙 yet: the dialog still asks for one.
HONG = {'id': 99, 'fullname': '홍길동', 'phone': '010-1234-5678', 'memberType': 'MEMBER',
        'churchId': None, 'churchName': ''}
MEMBERS = [MEMBER, HONG]
PARTNER = {'id': 7, 'name': '청운초등학교', 'contactName': '함은숙', 'phone': '010-1111-2222',
           'address': '서울 종로구 자하문로 1'}
# A 거래처 whose 담당자 is the member 이용식.
OWNED = {'id': 8, 'name': '소담', 'contactName': '이용식', 'centerName': '서대문남', 'source': 'ADMIN',
         'phone': '010-5555-6666', 'address': '서울 마포구 소담로 2'}
PARTNERS = [PARTNER, OWNED]


@pytest.fixture(autouse=True)
def environment(monkeypatch):
    monkeypatch.setenv('KAKAO_SKILL_SECRET', SECRET)
    monkeypatch.setenv('DRY_RUN', 'true')
    monkeypatch.delenv('RECEIVER_DATABASE_URL', raising=False)
    monkeypatch.delenv('ANTHROPIC_API_KEY', raising=False)
    main.lookups.clear()
    main.deferred.clear()
    monkeypatch.setattr(main, 'memory', MemoryStore())


@pytest.fixture
def api(monkeypatch):
    backend = AsyncMock()
    backend.admin_id = 1
    backend.login.return_value = {'Authorization': 'Bearer fake'}
    backend.catalog.return_value = CATALOG
    backend.churches.return_value = CHURCHES
    backend.members.side_effect = lambda http, headers, name: [m for m in MEMBERS if name in m['fullname']]
    backend.partners.side_effect = lambda http, headers, q: [p for p in PARTNERS if q in p['name']]
    backend.create.side_effect = lambda http, headers, payload: httpx.Response(
        201, json={'id': 9, 'userId': payload['userId'], 'orderNumber': 'SYN0123456789'})
    monkeypatch.setattr(main, 'Backend', lambda: backend)
    monkeypatch.setattr(main, 'client', AsyncMock)  # No TLS setup per message in tests.
    return backend


@pytest.fixture
def live(monkeypatch, api):
    monkeypatch.setenv('DRY_RUN', 'false')
    monkeypatch.setenv('RECEIVER_DATABASE_URL', 'unused-mocked-database')
    state = MemoryStore()
    monkeypatch.setattr(main, 'store', state)
    return state, api


def say(text, owner='u1'):
    r = CLIENT.post('/kakao/order', headers=HEADERS, json={'userRequest': {'utterance': text, 'user': {'id': owner}}})
    assert r.status_code == 200, r.text
    template = r.json()['template']
    return template['outputs'][0]['simpleText']['text'], [q['messageText'] for q in template.get('quickReplies', [])]


def complete_new_orderer(owner='u1'):
    say(ORDER, owner)
    say('중부', owner)
    say('홍길동 010-1234-5678', owner)
    text, choices = say('서대문', owner)
    assert choices == ['서대문남', '서대문북']
    say('서대문남', owner)
    say('맞아요', owner)
    return say('택배', owner)


# ---------------------------------------------------------------- receiver basics

def test_auth_and_malformed():
    body = {'userRequest': {'utterance': '연결확인', 'user': {'id': 'u1'}}}
    assert CLIENT.post('/kakao/order', json=body).status_code == 401
    assert CLIENT.post('/kakao/order', headers=HEADERS, json={}).status_code == 400
    assert CLIENT.post('/kakao/order', headers=HEADERS, content='a'*33000).status_code == 413


def test_missing_secret(monkeypatch):
    monkeypatch.delenv('KAKAO_SKILL_SECRET')
    body = {'userRequest': {'utterance': '연결확인', 'user': {'id': 'u1'}}}
    assert CLIENT.post('/kakao/order', headers=HEADERS, json=body).status_code == 503


def test_live_mode_requires_database(monkeypatch, api):
    monkeypatch.setenv('DRY_RUN', 'false')
    text, _ = say(ORDER)
    assert '오류' in text and api.create.await_count == 0


def test_test_memory_store_allows_live_mode_without_database(monkeypatch):
    monkeypatch.setenv('DRY_RUN', 'false')
    monkeypatch.delenv('RECEIVER_DATABASE_URL', raising=False)
    monkeypatch.setenv('TEST_MEMORY_STORE', 'true')
    assert main.storage() is main.memory
    monkeypatch.delenv('TEST_MEMORY_STORE')
    with pytest.raises(ValueError):
        main.storage()


def test_error_reply_names_the_cause(api):
    request = httpx.Request('GET', 'https://order.sanc.soy/api/stock-inventory')
    api.catalog.side_effect = httpx.HTTPStatusError('denied', request=request,
                                                    response=httpx.Response(401, request=request))
    text, _ = say(ORDER)
    assert '오류 코드: HTTPStatusError 401 /api/stock-inventory' in text
    api.catalog.side_effect = httpx.ReadTimeout('slow', request=request)
    text, _ = say(ORDER)
    assert '오류 코드: ReadTimeout /api/stock-inventory' in text


def test_greeting_does_not_start_an_order(api):
    text, _ = say('안녕하세요')
    assert text == main.NOT_ORDER_REPLY and api.catalog.await_count == 0


# ---------------------------------------------------------------- extraction

def test_extract_labelled_chat_order():
    found = extract('27일납품\n진간장 360ml 2박스\n청운초등학교\n\n주문자 성명: 이용식,\n전화번호: 01027781400\n'
                    '배달시간: 05:00\n주문매장: 중부\n상세주소: 서소문로 55-6 으로 검색, 상세주소:1층',
                    dt.date(2026, 10, 14))
    assert found['date'] == '2026-10-27' and found['store'] == 'JUNGBU'
    assert found['items'] == [{'name': '진간장 360ml', 'qty': 2, 'unit': '박스'}]
    assert (found['orderer_name'], found['orderer_phone']) == ('이용식', '010-2778-1400')
    assert found['time'] == {'ampm': '오전', 'time': '05:00'}
    assert found['unknown'] == ['청운초등학교'] and found['address'] == '서소문로 55-6 으로 검색 1층'


@pytest.mark.parametrize('text', [
    '11월 10일, 1급진간장 1.8리터 10개, 신선유통 주문합니다.(테스트)',
    '1급진간장 1.8리터 10개 / 신선유통 / 11/10 납품',
    '신선유통, 11월 10일까지, 1급진간장 1.8리터 10개 주문 부탁드립니다!',
])
def test_any_part_order_and_courtesy_endings(text):
    found = extract(text, dt.date(2026, 10, 27))
    assert found['date'] == '2026-11-10' and found['unknown'] == ['신선유통']
    assert found['items'] == [{'name': '1급진간장 1.8리터', 'qty': 10, 'unit': '개'}]


def test_day_only_date_rolls_to_next_month():
    assert extract('3일 납품, 진간장 1박스', dt.date(2026, 10, 28))['date'] == '2026-11-03'
    assert extract('3일 납품, 진간장 1박스', dt.date(2026, 12, 28))['date'] == '2027-01-03'


@pytest.mark.parametrize('text', [
    '신선유통, 2099-02-30, 진간장 3박스',
    '신선유통, 2099-10-21, 진간장 0박스',
    '신선유통, 2099-10-21, 진간장 3박스, 진간장 3박스',
    '2099-11-10, 2099-11-11, 진간장 3박스',
    '2099-11-10, 진간장 3박스, 남부, 서부',
    '신선유통, 9월 21일, 진간장 3박스',
])
def test_invalid_or_ambiguous_inputs_rejected(text):
    with pytest.raises(OrderError):
        extract(text, dt.date(2026, 10, 14))


@pytest.mark.parametrize('text, expected', [
    ('오전 10시', ('오전', '10:00')), ('오후 2시 반', ('오후', '02:30')), ('14:30', ('오후', '02:30')),
    ('12시', ('오후', '12:00')), ('새벽 5시', ('오전', '05:00')),
])
def test_delivery_time(text, expected):
    t = parse_time(text)
    assert (t['ampm'], t['time']) == expected


def test_product_matching_rules():
    assert [p['code'] for p in match_products(CATALOG, {'name': '1급진간장 1.8리터', 'unit': '박스'})] == ['A']
    assert [p['code'] for p in match_products(CATALOG, {'name': '1급진간장 1.8L', 'unit': '개'})] == ['B']
    assert [p['code'] for p in match_products(CATALOG, {'name': '진간장 360ml', 'unit': '박스'})] == ['C']
    assert {p['code'] for p in match_products(CATALOG, {'name': '간장 360ml', 'unit': '박스'})} == {'C', 'D'}
    assert match_products(CATALOG, {'name': '1급진간장 1.8L', 'unit': '병'}) == []
    assert [p['code'] for p in match_products(CATALOG, {'name': '명절 선물세트 1호', 'unit': '박스'})] == ['E']


def test_catalog_names_with_bare_units_and_tong():
    catalog = [{'code': 'F', 'productName': '생명물간장 860mL(박스)', 'category': '일반품'},
               {'code': 'G', 'productName': '생명물간장 120mL(70개입)박스', 'category': '일반품'},
               {'code': 'H', 'productName': '1급진간장 500mL박스', 'category': '일반품'},
               {'code': 'I', 'productName': '* 생명물간장 13L(개)', 'category': '일반품'},
               {'code': 'J', 'productName': '* 생명물간장 120mL(16개입)', 'spec': '120mL(통)', 'category': '일반품'},
               {'code': 'K', 'productName': '* 생명물간장 860mL(개)', 'category': '일반품', 'openStock': False}]
    codes = lambda name, unit: [p['code'] for p in match_products(catalog, {'name': name, 'unit': unit})]
    assert codes('생명물간장 860ml', '통') == ['F']
    assert codes('생명물간장 120ml', '박스') == ['G']
    assert codes('생명물간장 120ml', '통') == ['G', 'J']  # Asks which one.
    assert codes('1급진간장 500ml', '박스') == ['H']
    assert codes('생명물간장 13L', '통') == ['I']
    assert codes('생명물간장 860ml', '병') == []


def test_church_search_matches_order_form():
    assert [c['name'] for c in search_churches(CHURCHES, '5')] == ['원주']
    assert [c['name'] for c in search_churches(CHURCHES, '서울')] == ['서대문남', '서대문북']
    assert [c['name'] for c in search_churches(CHURCHES, '서대문남')] == ['서대문남']


# ---------------------------------------------------------------- dialog

def test_asks_only_missing_fields_then_previews(api):
    text, choices = say(ORDER)
    assert '매장' in text and choices == ['남부', '중부', '서부']
    text, _ = say('중부')
    assert '주문자 성함과 전화번호' in text
    text, _ = say('홍길동 010-1234-5678')
    assert '중앙을 검색' in text
    say('서대문')
    text, choices = say('서대문남')
    assert '함은숙' in text and choices == ['맞아요', '직접 입력']
    text, choices = say('맞아요')
    assert choices == ['택배', '배달']
    text, choices = say('택배')
    assert '[테스트 모드]' in text and '기존 회원' in text and '150,000원' in text
    assert choices == ['확정', '취소']
    text, _ = say(choices[0])
    assert '주문앱에는 보내지 않았습니다' in text and api.create.await_count == 0


def test_orderer_not_in_member_list_is_refused(api):
    say(ORDER)
    say('중부')
    text, _ = say('김없음 010-9999-0000')
    assert "회원명단에서 '김없음 010-9999-0000' 회원을 찾지 못했습니다" in text
    text, _ = say('이용식 010-2778-1400')
    assert '함은숙' in text  # The member's own 중앙 is used, so the recipient comes next.


def test_orderer_comes_from_the_partner_owner(api):
    # No orderer in the order: 소담 is in 거래처관리 with 담당자 이용식, a member.
    text, choices = say('2099-11-10, 1급진간장 1.8L 10박스, 남부, 소담, 택배')
    assert "거래처에서 '소담'" in text and '맞아요' in choices  # No orderer question first.
    text, choices = say('맞아요')
    assert '주문자: 이용식 010-2778-1400' in text and '중앙: 서대문남' in text and '기존 회원' in text


def test_member_named_in_the_order_becomes_the_orderer(api):
    # Not a 거래처, but the 받는분 is a member.
    text, _ = say('2099-11-10, 1급진간장 1.8L 10박스, 남부, 서대문남 회관, 받는분: 이용식 010-2778-1400, '
                  '주소: 서울 서대문구 1, 택배')
    assert '주문자: 이용식 010-2778-1400' in text


def test_several_owners_are_offered(api, monkeypatch):
    twin = {**MEMBER, 'id': 56, 'phone': '010-2778-9999', 'churchName': '원주', 'churchId': 5}
    monkeypatch.setattr(sys.modules[__name__], 'MEMBERS', [MEMBER, twin, HONG])
    text, choices = say('2099-11-10, 1급진간장 1.8L 10박스, 남부, 청운초등학교, 받는분: 이용식 010-1111-2222, '
                        '주소: 서울 종로구 자하문로 1, 택배')
    assert '주문자(회원)를 골라' in text and choices == ['1', '2', '다른 분 주문']
    text, _ = say('2')
    assert '주문자: 이용식 010-2778-9999' in text and '중앙: 원주' in text


def test_wrong_answer_reasks_same_question(api):
    say(ORDER)
    text, choices = say('동부')
    assert '남부, 중부, 서부' in text and choices == ['남부', '중부', '서부']


def test_profile_is_offered_and_proxy_order_asks_again(api):
    complete_new_orderer()
    text, choices = say('2099-11-10, 1급진간장 1.8L 12박스, 청운초등학교, 남부')
    assert '홍길동 님(010-1234-5678)인가요' in text and choices == ['네', '다른 분 주문']
    text, _ = say('다른 분 주문')
    assert '주문자 성함과 전화번호' in text
    text, _ = say('이용식 010-2778-1400')
    assert '받는분: 함은숙' in text  # existing member: church comes from the member


def test_ambiguous_product_choice(api):
    text, choices = say('2099-11-10, 간장 360ml 2박스, 청운초등학교')
    assert choices == ['1', '2'] and '진간장 360mL(박스)' in text
    text, _ = say('2')
    assert '매장' in text


def test_unknown_product_reasks(api):
    text, _ = say('2099-11-10, 고추장 2박스, 청운초등학교')
    assert '찾지 못했습니다' in text
    text, _ = say('진간장 360ml 2박스')
    assert '매장' in text


def test_unknown_partner_asks_for_recipient(api):
    text, _ = say('2099-11-10, 진간장 360ml 2박스, 신선유통, 남부, 이용식 010-2778-1400')
    assert '거래처관리에' in text and '성함, 연락처, 주소' in text
    say('김철수 010-3333-4444 부산 해운대구 1')
    text, choices = say('배달')
    assert '배달 시간' in text
    text, choices = say('오전 10시')
    assert '김철수' in text and choices[0] == '확정'


def test_recipient_in_the_order_is_kept_when_the_company_is_asked(api):
    text, _ = say('2099-11-10, 진간장 360ml 2박스, 남부, 이용식 010-2778-1400\n'
                  '받는분: 김철수 010-3333-4444\n주소: 부산 해운대구 1')
    assert '받는 곳' in text
    text, choices = say('청운초등학교')  # A 거래처 with another recipient (함은숙).
    assert choices == ['택배', '배달']
    text, _ = say('택배')
    assert '김철수 010-3333-4444' in text and '함은숙' not in text


def test_cancel_words_clear_session(api):
    say(ORDER)
    text, _ = say('취소')
    assert '취소했습니다' in text
    text, _ = say('중부')
    assert text == main.NOT_ORDER_REPLY


@pytest.mark.parametrize('text', [
    '영수증 좀 보내주세요',
    '지난번 주문 배송 언제 오나요?',
    'http://dn.kakaocdn.net/dn/abc/img.jpg',
])
def test_non_order_messages_point_to_the_store(api, text):
    reply_text, choices = say(text)
    assert reply_text == main.NOT_ORDER_REPLY and not choices and api.catalog.await_count == 0


class CallbackHttp:
    """Stands in for client(): records callback posts."""
    posted = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def aclose(self):
        pass

    async def post(self, url, json, timeout):
        CallbackHttp.posted.append((url, json))
        return httpx.Response(200, request=httpx.Request('POST', url))


CALLBACK = 'https://bot-api.kakao.com/callback/abc'


def say_with_callback(text, owner='u1'):
    r = CLIENT.post('/kakao/order', headers=HEADERS, json={'userRequest': {
        'utterance': text, 'user': {'id': owner}, 'callbackUrl': CALLBACK}})
    assert r.status_code == 200, r.text
    return r.json()


def test_fast_reply_with_callback_answers_directly(api, monkeypatch):
    CallbackHttp.posted = []
    monkeypatch.setattr(main, 'client', CallbackHttp)
    data = say_with_callback(ORDER)
    assert 'useCallback' not in data and '매장' in data['template']['outputs'][0]['simpleText']['text']
    assert CallbackHttp.posted == []


def test_slow_reply_goes_to_the_callback(api, monkeypatch):
    CallbackHttp.posted = []
    monkeypatch.setattr(main, 'client', CallbackHttp)
    monkeypatch.setattr(main, 'FAST_REPLY_SECONDS', 0.05)

    async def slow_catalog(*args):
        await asyncio.sleep(0.2)
        return CATALOG

    api.catalog.side_effect = slow_catalog
    data = say_with_callback(ORDER)
    assert data['useCallback'] is True
    url, result = CallbackHttp.posted[0]
    assert url == CALLBACK and '매장' in result['template']['outputs'][0]['simpleText']['text']


def test_catalog_and_churches_are_cached(api):
    complete_new_orderer()
    complete_new_orderer('u2')
    assert api.catalog.await_count == 1 and api.churches.await_count == 1


def test_vercel_and_pip_install_the_same_packages():
    # Vercel installs from pyproject.toml; a package only in requirements.txt crashes production on import.
    import pathlib
    import tomllib
    root = pathlib.Path(__file__).resolve().parent.parent
    project = tomllib.loads((root / 'pyproject.toml').read_text(encoding='utf-8'))['project']['dependencies']
    pinned = [line.strip() for line in (root / 'requirements.txt').read_text(encoding='utf-8').splitlines()
              if line.strip() and not line.startswith('#')]
    assert sorted(project) == sorted(pinned)


# ---------------------------------------------------------------- handwritten order photos

PHOTO = 'http://dn.kakaocdn.net/dn/abc/order.jpg'


@pytest.fixture
def reader(monkeypatch):
    monkeypatch.setenv('ANTHROPIC_API_KEY', 'test')
    read = AsyncMock(return_value='2099-11-10\n1급진간장 1.8L 10박스\n청운초등학교')
    monkeypatch.setattr(main.photo, 'transcribe', read)
    return read


def test_image_url_detection():
    assert main.photo.image_url(PHOTO, {}) == PHOTO
    assert main.photo.image_url('사진', {'media': {'type': 'image', 'url': 'https://talk.kakaocdn.net/a.jpg'}}) \
        == 'https://talk.kakaocdn.net/a.jpg'
    assert main.photo.image_url('http://evil.example/kakaocdn.net.jpg', {}) is None
    assert main.photo.image_url('1급진간장 1.8L 10박스', {}) is None


def test_large_phone_photo_is_shrunk_to_an_upright_jpeg():
    import io
    from PIL import Image
    big = io.BytesIO()
    exif = Image.Exif()
    exif[0x0112] = 6  # Orientation: rotate 90° clockwise to view.
    Image.new('RGB', (4000, 3000), 'white').save(big, 'PNG', exif=exif)
    data = main.photo.shrink(big.getvalue())
    with Image.open(io.BytesIO(data)) as img:
        assert img.format == 'JPEG' and img.size == (1176, 1568)


def test_unreadable_image_bytes_raise_photo_error():
    with pytest.raises(main.photo.PhotoError):
        main.photo.shrink(b'\xff\xd8\xff' + b'not really a jpeg')


def test_photo_order_enters_the_text_flow(api, reader):
    assert say(PHOTO) == (main.PHOTO_READING, ['결과 확인'])
    text, choices = say('결과 확인')
    assert text.startswith('사진에서 읽은 주문:\n2099-11-10') and '매장' in text
    assert choices == ['남부', '중부', '서부']
    reader.assert_awaited_once_with(PHOTO, [p['productName'] for p in CATALOG])
    assert '읽지 못한 글자' not in text
    text, _ = say('중부')  # The order continues as a normal chat order.
    assert '주문자' in text or '010' in text


def test_unreadable_letters_are_flagged(api, reader):
    reader.return_value = '2099-11-10\n1급진간장 1.8L 10박스\n청운초등학교\n주소: 전남 ?안군'
    say(PHOTO)
    text, _ = say('결과 확인')
    assert main.PHOTO_UNSURE.strip() in text


def test_order_photo_without_a_readable_quantity_asks_for_text(api, reader):
    reader.return_value = '생명물간장 860mL 15?\n주소: 전남 무안군 삼향읍'
    say(PHOTO)
    text, _ = say('결과 확인')
    assert text.startswith('사진에서 읽은 주문:\n생명물간장') and main.PHOTO_INCOMPLETE in text
    assert main.NOT_ORDER_REPLY not in text


def test_two_recipient_note_shows_the_reading_and_the_reason(api, reader):
    reader.return_value = ('2099-11-10\n1급진간장 1.8L 1박스\n받는분: 갑 010-1111-1111\n'
                           '1급진간장 1.8L 1박스\n받는분: 을 010-2222-2222')
    say(PHOTO)
    text, _ = say('결과 확인')
    assert text.startswith('사진에서 읽은 주문:\n2099-11-10') and '반복' in text and main.PHOTO_SPLIT in text


def test_photo_is_read_without_the_catalog_when_it_fails(api, reader):
    api.catalog.side_effect = httpx.ConnectError('down')
    say(PHOTO)
    say('결과 확인')
    reader.assert_awaited_once_with(PHOTO, [])


def test_prompt_lists_store_products_without_markers():
    text = main.photo.prompt(['* 1급진간장 1.8L(박스)', '* 1급진간장 1.8L(박스)', '', '진간장 360mL(박스)'])
    assert text.endswith('매장 상품 목록:\n1급진간장 1.8L(박스)\n진간장 360mL(박스)')
    assert main.photo.prompt([]) == main.photo.PROMPT


def test_photo_that_is_not_an_order(api, reader):
    reader.return_value = main.photo.NOT_ORDER
    say(PHOTO)
    assert say('결과 확인') == (main.NOT_ORDER_REPLY, [])


def test_unreadable_photo(api, reader):
    reader.side_effect = main.photo.PhotoError('x')
    say(PHOTO)
    assert say('결과 확인') == (main.PHOTO_FAILED, [])


def test_result_is_shown_once_then_check_means_order_status(api, reader):
    say(PHOTO)
    say('결과 확인')
    text, _ = say('결과 확인')
    assert '진행 중인 주문이 없습니다' in text


def test_photo_still_being_read(api, reader, monkeypatch):
    # A task that is still running (as on Vercel, where reading takes ~10 s) answers "still working".
    class Running:
        def done(self):
            return False

    monkeypatch.setattr(main, 'wait_briefly', AsyncMock())
    main.deferred['u1'] = (main.time.monotonic(), Running())
    assert say('결과 확인') == (main.STILL_WORKING, ['결과 확인'])
    assert say('1급진간장 1.8L 10박스') == (main.STILL_WORKING, ['결과 확인'])
    assert 'u1' in main.deferred


def test_slow_text_step_without_callback_is_fetched_with_check(api, monkeypatch):
    monkeypatch.setattr(main, 'FAST_REPLY_SECONDS', 0.05)

    async def slow_catalog(*args):
        await asyncio.sleep(0.2)
        return CATALOG

    api.catalog.side_effect = slow_catalog
    assert say(ORDER) == (main.CHECKING, ['결과 확인'])
    text, choices = say('결과 확인')
    assert '매장' in text and choices == ['남부', '중부', '서부']


def test_photo_with_callback_answers_later(api, reader, monkeypatch):
    posted = []

    class Http:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def aclose(self):
            pass

        async def post(self, url, json, timeout):
            posted.append((url, json))
            return httpx.Response(200, request=httpx.Request('POST', url))

    monkeypatch.setattr(main, 'client', Http)
    callback = 'https://bot-api.kakao.com/callback/abc'
    r = CLIENT.post('/kakao/order', headers=HEADERS, json={'userRequest': {
        'utterance': '사진', 'user': {'id': 'u1'}, 'callbackUrl': callback,
        'params': {'media': {'type': 'image', 'url': PHOTO}}}})
    assert r.json()['useCallback'] is True
    assert posted[0][0] == callback
    assert posted[0][1]['template']['outputs'][0]['simpleText']['text'].startswith('사진에서 읽은 주문:')


def test_foreign_callback_url_is_ignored(api, reader):
    r = CLIENT.post('/kakao/order', headers=HEADERS, json={'userRequest': {
        'utterance': PHOTO, 'user': {'id': 'u1'}, 'callbackUrl': 'https://evil.example/cb'}})
    assert 'useCallback' not in r.json()


def test_new_full_order_replaces_session(api):
    say(ORDER)
    text, _ = say('2099-11-12, 진간장 360ml 2박스, 청운초등학교')
    assert '매장' in text


# ---------------------------------------------------------------- submission

def decode_lines(notes):
    blob = notes.split('배송상세:')[1]
    return json.loads(base64.urlsafe_b64decode(blob + '=' * (-len(blob) % 4)))['lines']


def test_existing_member_delivery_payload(live):
    state, api = live
    say('2099-11-10, 진간장 360ml 2박스, 청운초등학교, 남부, 배달, 오전 10시, 주문자: 이용식 010-2778-1400')
    _, choices = say('맞아요')
    text, _ = say(choices[0])
    assert 'SYN0123456789' in text
    payload = api.create.call_args.args[2]
    assert payload['userId'] == 55 and 'ordererProfile' not in payload
    assert payload['items'] == [{'productName': '* 진간장 360mL(박스)', 'quantity': 2, 'price': 12000.0}]
    assert payload['totalAmount'] == 24000
    notes = payload['notes']
    for segment in ('주문자:이용식관', '연락처:010-2778-1400', '중앙:서대문남', '배달업체명:청운초등학교',
                    '배달일:2099-11-10 오전 10:00', '받는분:함은숙 / 010-1111-2222 / 서울 종로구 자하문로 1',
                    '주문작업지역:남부(기장)', '지부매장:남부(기장)', '인사장종류:없음',
                    '[배달] * 진간장 360mL(박스) 2개'):
        assert segment in notes
    assert payload['shipment'] == {'fulfillmentType': 'PARCEL', 'carrier': '청운초등학교',
                                   'deliveryAddress': '서울 종로구 자하문로 1',
                                   'estimatedWindow': '2099-11-10T10:00:00.000Z'}
    line = decode_lines(notes)[0]
    assert line['product'] == '* 진간장 360mL(박스)' and line['ship']['deliveryTime'] == '10:00'
    assert payload['extraNote'].startswith('카카오접수:')


def test_member_without_church_parcel_payload(live):
    state, api = live
    api.create.side_effect = None
    api.create.return_value = httpx.Response(201, json={'id': 10, 'userId': 99, 'orderNumber': 'SYN0000000010'})
    text, choices = complete_new_orderer()
    text, _ = say(choices[0])
    assert 'SYN0000000010' in text
    payload = api.create.call_args.args[2]
    assert payload['userId'] == 99 and 'ordererProfile' not in payload
    assert '중앙:서대문남' in payload['notes']
    assert '택배발송일:2099-11-10' in payload['notes'] and '주문작업지역:중부(덕소)' in payload['notes']
    assert '보내는사람:홍길동 / 010-1234-5678 / 서울 종로구 자하문로 1' in payload['notes']
    assert payload['shipment']['estimatedWindow'] == '2099-11-10T09:00:00.000Z'


def test_confirm_replay_and_duplicate_order(live):
    state, api = live
    text, choices = complete_new_orderer()
    say(choices[0])
    say(choices[0])
    assert api.create.await_count == 1


def test_other_user_cannot_confirm(live):
    state, api = live
    _, choices = complete_new_orderer()
    text, _ = say(choices[0], owner='u2')
    assert '진행 중인 주문이 없습니다' in text and api.create.await_count == 0


def test_timeout_never_reposts(live):
    state, api = live
    api.create.side_effect = httpx.ReadTimeout('simulated')
    _, choices = complete_new_orderer()
    text, _ = say(choices[0])
    assert '확인이 필요' in text
    text, choices = say(choices[0])
    assert choices == ['결과 확인'] and '확인이 필요' in text
    text, _ = say('결과 확인')
    assert api.create.await_count == 1 and list(state.rows.values())[-1]['status'] == 'unknown'


def test_expired_draft(live):
    state, api = live
    _, choices = complete_new_orderer()
    list(state.rows.values())[-1]['fresh'] = False
    text, _ = say(choices[0])
    assert '만료' in text and api.create.await_count == 0


def test_cancelled_draft(live):
    state, api = live
    _, choices = complete_new_orderer()
    text, _ = say(choices[1])
    assert '취소되었습니다' in text
    say(choices[0])
    assert api.create.await_count == 0


def test_chat_never_shows_confirmation_id(live):
    state, api = live
    api.create.side_effect = httpx.ReadTimeout('simulated')
    text, choices = complete_new_orderer()
    identifier = list(state.rows)[-1]
    for message in [(text, choices), say(choices[0]), say('결과 확인')]:
        assert identifier not in message[0] and not any(identifier in c for c in message[1])


def test_buttons_confirm_the_draft_shown_last(live):
    state, api = live
    first = '2099-11-10, 진간장 360ml 2박스, 청운초등학교, 남부, 택배, 주문자: 이용식 010-2778-1400'
    second = '2099-11-11, 진간장 360ml 3박스, 청운초등학교, 남부, 택배, 주문자: 이용식 010-2778-1400'
    for order in (first, second, first):  # The first draft is reshown last.
        say(order)
        say('맞아요')
    say('주문 확정')
    assert api.create.await_count == 1
    assert api.create.await_args.args[2]['items'][0]['quantity'] == 2


def test_old_id_buttons_still_work(live):
    state, api = live
    complete_new_orderer()
    say('확정 ' + list(state.rows)[-1])
    assert api.create.await_count == 1


def test_concurrent_confirm_claims_once(live):
    state, api = live
    _, choices = complete_new_orderer()
    body = main.SkillRequest.model_validate({'userRequest': {'utterance': choices[0], 'user': {'id': 'u1'}}})

    async def run():
        return await asyncio.gather(main.process(body), main.process(body))
    asyncio.run(run())
    assert api.create.await_count == 1


@pytest.mark.parametrize('status, result', [
    (202, {'id': 9, 'userId': 99, 'orderNumber': 'SYN1'}),
    (201, {'id': 9, 'userId': 99}),
    (201, {'id': 0, 'userId': 99, 'orderNumber': 'SYN1'}),
    (201, {'id': 9, 'orderNumber': 'SYN1'}),
])
def test_unconfirmed_api_response_never_reports_success(live, status, result):
    state, api = live
    api.create.side_effect = None
    api.create.return_value = httpx.Response(status, json=result)
    _, choices = complete_new_orderer()
    text, _ = say(choices[0])
    assert '접수되었습니다' not in text


def test_existing_member_response_must_match_owner(live):
    state, api = live
    api.create.side_effect = None
    api.create.return_value = httpx.Response(201, json={'id': 9, 'userId': 77, 'orderNumber': 'SYN1'})
    say('2099-11-10, 진간장 360ml 2박스, 청운초등학교, 남부, 택배, 주문자: 이용식 010-2778-1400')
    _, choices = say('맞아요')
    text, _ = say(choices[0])
    assert '확인이 필요' in text


def test_nonadmin_token_rejected_before_any_order(monkeypatch):
    from backend import Backend
    claims = base64.urlsafe_b64encode(json.dumps({'sub': 5, 'role': 'member'}).encode()).decode().rstrip('=')
    monkeypatch.setenv('SANC_API_TOKEN', f'h.{claims}.s')
    with pytest.raises(RuntimeError, match='관리자 토큰이 아님'):
        asyncio.run(Backend().login(None))


def test_missing_token_is_a_clear_setting_error(monkeypatch):
    for name in ('SANC_API_TOKEN', 'SANC_LOGIN_ID', 'SANC_LOGIN_PW'):
        monkeypatch.delenv(name, raising=False)
    text, _ = say(ORDER)
    assert '오류 코드: 설정 오류: SANC_API_TOKEN 없음' in text


def test_admin_token_gives_admin_id(monkeypatch):
    from backend import Backend
    claims = base64.urlsafe_b64encode(json.dumps({'sub': 284, 'role': 'admin'}).encode()).decode().rstrip('=')
    monkeypatch.setenv('SANC_API_TOKEN', f'h.{claims}.s')
    api = Backend()
    asyncio.run(api.login(None))
    assert api.admin_id == 284 and api.base == 'https://order.sanc.soy'


def jwt(**payload):
    body = base64.urlsafe_b64encode(json.dumps({'sub': 7, 'role': 'admin', **payload}).encode()).decode().rstrip('=')
    return f'h.{body}.s'


def answer(path, status, data):
    return httpx.Response(status, json=data, request=httpx.Request('POST', 'https://order.sanc.soy' + path))


@pytest.fixture
def account(monkeypatch):
    monkeypatch.delenv('SANC_API_TOKEN', raising=False)
    monkeypatch.setenv('SANC_LOGIN_ID', 'bot')
    monkeypatch.setenv('SANC_LOGIN_PW', 'pw')
    from backend import Backend
    return Backend(), MemoryStore(), AsyncMock()


def test_login_once_then_reuse_cached_token(account):
    import time
    api, cache, http = account
    token = jwt(exp=time.time() + 20 * 3600)
    http.post.return_value = answer('/api/auth/login', 200, {'accessToken': token, 'user': {'id': 7, 'role': 'admin'}})
    first = asyncio.run(api.login(http, cache))
    second = asyncio.run(api.login(http, cache))
    assert first == second == {'Authorization': 'Bearer ' + token}
    assert http.post.call_count == 1 and asyncio.run(cache.token()) == token and api.admin_id == 7


def test_cached_token_near_expiry_is_refreshed(account):
    import time
    api, cache, http = account
    old, new = jwt(exp=time.time() + 3600), jwt(exp=time.time() + 24 * 3600)
    asyncio.run(cache.save_token(old))
    http.post.return_value = answer('/api/auth/refresh', 200, {'accessToken': new})
    assert asyncio.run(api.login(http, cache)) == {'Authorization': 'Bearer ' + new}
    assert http.post.call_args.args[0].endswith('/api/auth/refresh') and asyncio.run(cache.token()) == new


def test_failed_refresh_keeps_valid_token(account):
    import time
    api, cache, http = account
    old = jwt(exp=time.time() + 3600)
    asyncio.run(cache.save_token(old))
    http.post.return_value = answer('/api/auth/refresh', 500, {})
    assert asyncio.run(api.login(http, cache)) == {'Authorization': 'Bearer ' + old}
    assert asyncio.run(cache.token()) == old


def test_expired_cached_token_logs_in_again(account):
    import time
    api, cache, http = account
    asyncio.run(cache.save_token(jwt(exp=time.time() - 10)))
    fresh = jwt(exp=time.time() + 24 * 3600)
    http.post.return_value = answer('/api/auth/login', 200, {'accessToken': fresh, 'user': {'id': 7, 'role': 'admin'}})
    asyncio.run(api.login(http, cache))
    assert http.post.call_args.args[0].endswith('/api/auth/login') and asyncio.run(cache.token()) == fresh


def test_rejected_token_is_forgotten(api):
    asyncio.run(main.memory.save_token('stale'))
    request = httpx.Request('GET', 'https://order.sanc.soy/api/stock-inventory')
    api.catalog.side_effect = httpx.HTTPStatusError('401', request=request, response=httpx.Response(401, request=request))
    text, _ = say(ORDER)
    assert '401 /api/stock-inventory' in text and asyncio.run(main.memory.token()) is None
