"""Read a photographed handwritten order with Claude and return it as order text for orders.extract()."""
import base64
import io
import os
from urllib.parse import urlsplit

import anthropic
import httpx
from PIL import Image, ImageOps

MODEL = 'claude-opus-5-5'
MAX_DOWNLOAD = 20 * 1024 * 1024  # Phone photos are often 5-10 MB; they are shrunk before sending.
MAX_SIDE = 1568  # Longest side Claude uses without downscaling it again; handwriting stays readable.
NOT_ORDER = '주문아님'
IMAGE_HOSTS = ('kakaocdn.net', 'kakao.com')
SIGNATURES = (b'\xff\xd8\xff', b'\x89PNG', b'GIF8', b'RIFF')

PROMPT = f"""이 사진은 간장 매장에 보내는 손글씨(또는 인쇄) 주문서일 수 있습니다.
사진에 적힌 주문 내용을 아래 형식의 글로 옮겨 주세요. 사진에 없는 값은 쓰지 말고 추측하지 마세요.

상품 한 줄에 하나: 상품명 용량 수량단위 (예: 1급진간장 1.8L 10박스)
납품일: 11월 10일
매장: 남부
주문자: 이름 010-0000-0000
중앙: 중앙 이름
받는 곳 업체 이름은 그대로 한 줄
받는분: 이름 010-0000-0000
주소: 주소
택배 또는 배달
배달시간: 오전 10시

읽는 방법:
- 상품명은 아래 '매장 상품 목록'에서 손글씨와 맞는 상품을 골라 목록의 이름대로 쓰세요(앞의 * 와 괄호의 단위는 빼고).
  맞는 상품이 없으면 손글씨 그대로 쓰세요. 수량의 숫자도 한 글자씩 확인하세요.
- 주소는 실제 한국 행정구역(시·도, 시·군·구, 읍·면·동)과 도로명으로 읽으세요. 손글씨가 실제 지명과 맞는지
  확인하고, 있을 수 없는 지명을 만들지 마세요.
- 확실히 읽을 수 없는 글자는 그 자리에 ? 를 쓰세요. 그럴듯한 다른 글자로 바꾸지 마세요.
- 보내는 사람(보낸이)은 쓰지 마세요.
- 설명이나 인사말은 붙이지 마세요.
영수증, 사진, 문의 등 주문서가 아니면 {NOT_ORDER} 한 단어만 쓰세요."""


class PhotoError(RuntimeError):
    """The photo could not be read. The message is safe to show to users."""


def image_url(utterance, params):
    """URL of an image the user sent, from params.media or a Kakao CDN link utterance, else None."""
    media = params.get('media') if isinstance(params, dict) else None
    candidates = [media.get('url')] if isinstance(media, dict) and media.get('type', 'image') == 'image' else []
    candidates.append(utterance.strip())
    for url in candidates:
        if isinstance(url, str) and allowed(url, IMAGE_HOSTS, schemes=('http', 'https')):
            return url
    return None


def allowed(url, hosts, schemes=('https',)):
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    host = (parts.hostname or '').lower()
    return parts.scheme in schemes and any(host == h or host.endswith('.' + h) for h in hosts)


def configured():
    return bool(os.getenv('ANTHROPIC_API_KEY'))


async def download(url):
    async with httpx.AsyncClient(timeout=httpx.Timeout(5, connect=2), follow_redirects=True,
                                 trust_env=False, max_redirects=3) as http:
        async with http.stream('GET', url) as r:
            if r.status_code != 200 or not allowed(str(r.url), IMAGE_HOSTS, schemes=('http', 'https')):
                raise PhotoError('사진을 받지 못했습니다.')
            data = bytearray()
            async for chunk in r.aiter_bytes():
                data.extend(chunk)
                if len(data) > MAX_DOWNLOAD:
                    raise PhotoError('사진이 너무 큽니다.')
    if not data.startswith(SIGNATURES):
        raise PhotoError('사진 형식을 읽을 수 없습니다.')
    return bytes(data)


def shrink(data):
    """JPEG no larger than MAX_SIDE on its longest side, turned upright from the EXIF orientation."""
    try:
        with Image.open(io.BytesIO(data)) as img:
            img = ImageOps.exif_transpose(img)
            img.thumbnail((MAX_SIDE, MAX_SIDE))
            out = io.BytesIO()
            img.convert('RGB').save(out, 'JPEG', quality=85)
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        raise PhotoError('사진 형식을 읽을 수 없습니다.') from exc
    return out.getvalue()


def prompt(products):
    """PROMPT plus the store's product names, so handwriting is matched to products that exist."""
    names = sorted({p.lstrip('* ').strip() for p in products if p and p.strip()})
    if not names:
        return PROMPT
    return PROMPT + '\n\n매장 상품 목록:\n' + '\n'.join(names)


async def transcribe(url, products=()):
    """Order text read from the photo, or NOT_ORDER. products: catalog productName values."""
    data = shrink(await download(url))
    media_type = 'image/jpeg'
    # A key that is not scoped to a workspace needs the workspace named on every request.
    workspace = os.getenv('ANTHROPIC_WORKSPACE_ID', '').strip()
    client = anthropic.AsyncAnthropic(max_retries=1,
                                      default_headers={'anthropic-workspace-id': workspace} if workspace else None)
    try:
        response = await client.beta.messages.create(
            model=MODEL,
            max_tokens=16000,  # Thinking counts toward this.
            # Handwritten Korean (place names, product names, digits) misreads at low effort; accuracy
            # matters more than speed because the user waits behind [결과 확인] anyway.
            output_config={'effort': 'high'},
            betas=['server-side-fallback-2026-07-01'],
            fallbacks='default',
            messages=[{'role': 'user', 'content': [
                {'type': 'image', 'source': {'type': 'base64', 'media_type': media_type,
                                             'data': base64.standard_b64encode(data).decode()}},
                {'type': 'text', 'text': prompt(products)},
            ]}],
        )
    finally:
        await client.close()
    if response.stop_reason in ('refusal', 'max_tokens'):
        raise PhotoError('사진을 읽지 못했습니다.')
    text = '\n'.join(b.text for b in response.content if b.type == 'text').strip()
    if not text:
        raise PhotoError('사진을 읽지 못했습니다.')
    return NOT_ORDER if NOT_ORDER in text and len(text) < 20 else text
