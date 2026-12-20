import json
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError
from urllib.parse import quote
API_BASE = "https://" + "botapi.rubika.ir" + "/v3"

class RubikaAPIError(Exception):
    pass

class RubikaClient:

    def __init__(self, token, timeout=15):
        if not isinstance(token, str) or not token.strip():
            raise ValueError('A valid token is required.')
        self.token = token.strip()
        self.timeout = timeout

    def call(self, method, data=None):
        if not method.isidentifier():
            raise ValueError('Invalid API method.')
        safe_token = quote(self.token, safe='')
        url = f'{API_BASE}/{safe_token}/{method}'
        body = json.dumps(data or {}).encode('utf-8')
        request = Request(url, data=body, headers={'Content-Type': 'application/json'}, method='POST')
        try:
            with urlopen(request, timeout=self.timeout) as response:
                raw = response.read().decode('utf-8')
        except HTTPError as exc:
            raise RubikaAPIError(f'Rubika HTTP error: {exc.code}') from None
        except (URLError, TimeoutError, OSError):
            raise RubikaAPIError('Could not connect to Rubika API.') from None
        try:
            result = json.loads(raw)
        except (ValueError, TypeError):
            raise RubikaAPIError('Rubika returned invalid JSON.') from None
        if not isinstance(result, dict):
            raise RubikaAPIError('Invalid API response.')
        if result.get('status') != 'OK':
            status = str(result.get('status', 'UNKNOWN'))
            raise RubikaAPIError(f'Rubika rejected the request: {status}')
        return result.get('data', {})

    def get_me(self):
        data = self.call('getMe')
        return data.get('bot', data)

    def get_updates(self, offset_id=None, limit=20):
        if not isinstance(limit, int) or not 1 <= limit <= 100:
            raise ValueError('Limit must be between 1 and 100.')
        payload = {'limit': limit}
        if offset_id:
            payload['offset_id'] = str(offset_id)
        return self.call('getUpdates', payload)

    def get_chat(self, chat_id):
        if not chat_id:
            raise ValueError('chat_id is required.')
        return self.call('getChat', {'chat_id': str(chat_id)})

    def send_message(self, chat_id, text):
        if not chat_id or not isinstance(text, str) or (not text):
            raise ValueError('chat_id and text are required.')
        return self.call('sendMessage', {'chat_id': str(chat_id), 'text': text})
