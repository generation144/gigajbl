from contextlib import contextmanager
from dataclasses import asdict, dataclass
import ctypes as C
import ctypes.util
import json
from pathlib import Path
import queue
import re
import ssl
import sys
import threading
import time
import tkinter as tk
from tkinter import font, ttk
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPSHandler, HTTPRedirectHandler, Request, build_opener
from uuid import uuid4

ROOT = Path(__file__).resolve().parent
SCOPES = ('GIGACHAT_API_PERS', 'GIGACHAT_API_B2B', 'GIGACHAT_API_CORP')
KEY_ATTRS = {'application': 'org.local.VoiceAssistant', 'type': 'cloud-settings'}
LEGACY_KEY_ATTRS = KEY_ATTRS | {'type': 'gigachat'}
PROVIDERS = ('YandexGPT', 'GigaChat')
YAGPT = 'https://llm.api.cloud.yandex.net/foundationModels/v1/completion'
STT = 'https://stt.api.cloud.yandex.net/speech/v1/stt:recognize'
TTS = 'https://tts.api.cloud.yandex.net/speech/v1/tts:synthesize'
PLAYBACK_RATE = 24000
SYSTEM_PROMPT = 'Отвечай по-русски, кратко и по существу. Сначала дай ответ на вопрос.'
RATE = 16000
MAX_SECONDS = 28


@contextmanager
def keyring():
    import secretstorage

    with secretstorage.dbus_init() as connection:
        yield secretstorage.get_default_collection(connection)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class CloudClient:
    def __init__(self):
        context = ssl.create_default_context()
        self.http = build_opener(HTTPSHandler(context=context), NoRedirect())

    def request(self, service, url, authorization, body, content_type='application/json'):
        headers = {'Authorization': authorization, 'Content-Type': content_type}
        try:
            with self.http.open(Request(url, data=body, headers=headers), timeout=30) as reply:
                return reply.read()
        except HTTPError as exc:
            with exc:
                detail = exc.read(8192).decode(errors='replace').lower()
            hints = {
                400: 'Проверьте параметры и ID каталога, если он требуется.',
                401: 'Проверьте API-ключ сервисного аккаунта.',
                403: 'Проверьте роли сервисного аккаунта и права ключа.',
                404: 'Проверьте ID каталога и доступность модели.',
                429: 'Достигнут лимит запросов.',
            }
            hint = hints.get(exc.code, 'Повторите запрос позже.')
            if exc.code == 402 or any(word in detail for word in ('billing', 'payment', 'balance')):
                hint = 'Проверьте, привязан ли активный платёжный аккаунт к этому облаку.'
            elif exc.code == 403 and 'scope' in detail:
                hint = 'Проверьте, разрешён ли этому API-ключу доступ к выбранному сервису.'
            raise RuntimeError(f'{service}: HTTP {exc.code}. {hint}') from None
        except (URLError, TimeoutError, OSError):
            raise RuntimeError(f'{service}: не удалось подключиться. Проверьте сеть и системное время.') from None

    def yandex_answer(self, key, folder, question):
        body = json.dumps({
            'modelUri': f'gpt://{folder}/yandexgpt/latest',
            'completionOptions': {'stream': False, 'temperature': 0.2, 'maxTokens': '500'},
            'messages': [
                {'role': 'system', 'text': SYSTEM_PROMPT},
                {'role': 'user', 'text': question},
            ],
        }, ensure_ascii=False).encode()
        response = self.request('YandexGPT', YAGPT, f'Api-Key {key}', body)
        try:
            answer = json.loads(response)['result']['alternatives'][0]['message']['text'].strip()
        except (KeyError, IndexError, AttributeError, ValueError, TypeError):
            raise RuntimeError('YandexGPT вернул ответ в неожиданном формате.') from None
        if not answer:
            raise RuntimeError('YandexGPT вернул пустой ответ.')
        return answer

    def recognize(self, key, pcm):
        query = urlencode({
            'lang': 'ru-RU', 'topic': 'general', 'format': 'lpcm', 'sampleRateHertz': RATE,
        })
        result = self.request('SpeechKit — распознавание', f'{STT}?{query}',
                              f'Api-Key {key}', pcm, 'application/octet-stream')
        try:
            return json.loads(result)['result'].strip()
        except (KeyError, AttributeError, ValueError, TypeError):
            raise RuntimeError('SpeechKit вернул ответ распознавания в неожиданном формате.') from None

    def synthesize(self, key, text):
        text = re.sub(r'https?://\S+', 'ссылка', re.sub(r'[*#`_<>]', '', text)).strip()
        if not text:
            return b''
        body = urlencode({
            'text': text, 'lang': 'ru-RU', 'voice': 'alena',
            'format': 'lpcm', 'sampleRateHertz': PLAYBACK_RATE,
        }).encode()
        pcm = self.request('SpeechKit — озвучивание', TTS, f'Api-Key {key}', body,
                           'application/x-www-form-urlencoded')
        if not pcm or len(pcm) % 2:
            raise RuntimeError('SpeechKit вернул некорректные аудиоданные.')
        return pcm


@dataclass(frozen=True)
class Settings:
    provider: str
    yandex_key: str
    folder: str
    giga_key: str
    scope: str


class GigaChat:
    def __init__(self):
        context = ssl.create_default_context()
        context.load_verify_locations(cafile=str(ROOT / 'certs/russian-root.crt'))
        self.http = build_opener(HTTPSHandler(context=context), NoRedirect())
        self.token = None
        self.expires = 0

    def request(self, url, headers, body):
        try:
            with self.http.open(Request(url, data=body, headers=headers), timeout=30) as reply:
                return json.load(reply)
        except HTTPError as exc:
            hints = {
                400: 'Проверьте параметры запроса и выбранный тип доступа.',
                401: 'Проверьте ключ авторизации.',
                403: 'Проверьте права ключа и тип доступа.',
                429: 'Достигнут лимит запросов.',
            }
            raise RuntimeError(f'GigaChat вернул HTTP {exc.code}. {hints.get(exc.code, "")}') from None
        except (URLError, TimeoutError, OSError):
            raise RuntimeError('Не удалось подключиться к GigaChat. Проверьте сеть и системное время.') from None

    def ask(self, key, scope, text):
        identity = (key, scope)
        if self.token != identity or time.time() + 30 >= self.expires:
            reply = self.request(
                'https://ngw.devices.sberbank.ru:9443/api/v2/oauth',
                {'Authorization': f'Basic {key}', 'RqUID': str(uuid4()),
                 'Content-Type': 'application/x-www-form-urlencoded', 'Accept': 'application/json'},
                f'scope={scope}'.encode('ascii'),
            )
            self.access_token = reply['access_token']
            self.expires = float(reply['expires_at']) / 1000
            self.token = identity
        body = json.dumps({
            'model': 'GigaChat', 'max_tokens': 500,
            'messages': [
                {'role': 'system', 'content': SYSTEM_PROMPT},
                {'role': 'user', 'content': text},
            ],
        }, ensure_ascii=False).encode('utf-8')
        return self.request(
            'https://gigachat.devices.sberbank.ru/api/v1/chat/completions',
            {'Authorization': f'Bearer {self.access_token}', 'Content-Type': 'application/json',
             'Accept': 'application/json'}, body,
        )['choices'][0]['message']['content'].strip()


class SampleSpec(C.Structure):
    _fields_ = [('format', C.c_int), ('rate', C.c_uint32), ('channels', C.c_uint8)]


class BufferAttr(C.Structure):
    _fields_ = [(name, C.c_uint32) for name in ('maxlength', 'tlength', 'prebuf', 'minreq', 'fragsize')]


class AudioStream:
    def __init__(self, device, recording, rate):
        library = ctypes.util
        self.simple = C.CDLL(library.find_library('pulse-simple') or 'libpulse-simple.so.0')
        pulse = C.CDLL(library.find_library('pulse') or 'libpulse.so.0')
        pulse.pa_strerror.argtypes = [C.c_int]
        pulse.pa_strerror.restype = C.c_char_p
        self.strerror = pulse.pa_strerror
        self.error = C.c_int()
        self.simple.pa_simple_new.argtypes = [
            C.c_char_p, C.c_char_p, C.c_int, C.c_char_p, C.c_char_p,
            C.POINTER(SampleSpec), C.c_void_p, C.POINTER(BufferAttr), C.POINTER(C.c_int),
        ]
        self.simple.pa_simple_new.restype = C.c_void_p
        self.simple.pa_simple_free.argtypes = [C.c_void_p]
        for function in (self.simple.pa_simple_read, self.simple.pa_simple_write):
            function.argtypes = [C.c_void_p, C.c_void_p, C.c_size_t, C.POINTER(C.c_int)]
        self.simple.pa_simple_drain.argtypes = [C.c_void_p, C.POINTER(C.c_int)]
        spec = SampleSpec(3, rate, 1)  # PA_SAMPLE_S16LE
        attrs = BufferAttr(-1, -1, -1, -1, RATE // 5)
        self.stream = self.simple.pa_simple_new(
            None, b'Voice Assistant', 2 if recording else 1,
            device.encode() if device else None,
            b'Microphone' if recording else b'Voice reply',
            C.byref(spec), None, C.byref(attrs) if recording else None, C.byref(self.error),
        )
        if not self.stream:
            self.failure()

    def failure(self):
        message = self.strerror(self.error.value).decode(errors='replace')
        raise RuntimeError(f'Аудиоустройство недоступно: {message}')

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.simple.pa_simple_free(self.stream)

    def read(self):
        samples = C.create_string_buffer(RATE // 5)
        if self.simple.pa_simple_read(self.stream, samples, len(samples), C.byref(self.error)) < 0:
            self.failure()
        return samples.raw

    def play(self, pcm):
        if self.simple.pa_simple_write(self.stream, pcm, len(pcm), C.byref(self.error)) < 0:
            self.failure()
        if self.simple.pa_simple_drain(self.stream, C.byref(self.error)) < 0:
            self.failure()


def record_pcm(device, stop, ready):
    pcm = bytearray()
    with AudioStream(device, True, RATE) as stream:
        ready()
        expires = time.monotonic() + MAX_SECONDS
        while not stop.is_set() and time.monotonic() < expires and len(pcm) < RATE * 2 * MAX_SECONDS:
            pcm.extend(stream.read())
    return bytes(pcm)


class App:
    def __init__(self, root):
        self.root = root
        self.cloud = CloudClient()
        self.api = None
        self.events = queue.Queue()
        self.stop = threading.Event()
        self.busy = False
        root.title('Голосовой ассистент')
        root.geometry('1040x690')
        root.minsize(890, 620)
        background, surface, ink, muted = '#edf2f8', '#ffffff', '#13253e', '#50637b'
        accent = '#174d9b'
        root.configure(background=background)
        for name in ('TkDefaultFont', 'TkTextFont', 'TkMenuFont'):
            font.nametofont(name).configure(family='DejaVu Sans', size=10)
        style = ttk.Style(root)
        style.theme_use('clam')
        style.configure('TFrame', background=background)
        style.configure('Card.TFrame', background=surface)
        style.configure('TLabel', background=surface, foreground=ink)
        style.configure('Header.TLabel', background=background, font=('DejaVu Sans', 23, 'bold'))
        style.configure('Section.TLabel', font=('DejaVu Sans', 13, 'bold'))
        style.configure('Hint.TLabel', foreground=muted)
        style.configure('TButton', padding=(10, 7), background='#e8eef6', foreground=ink, borderwidth=0)
        style.map('TButton', background=[('active', '#dce7f5'), ('disabled', '#edf2f8')])
        style.configure('Primary.TButton', background=accent, foreground='white')
        style.map('Primary.TButton', background=[('active', '#103d80'), ('disabled', '#7994b6')])
        for kind in ('TEntry', 'TCombobox'):
            style.configure(kind, padding=5, fieldbackground='#f3f6fa', foreground=ink,
                            bordercolor='#d9e3ef', lightcolor='#d9e3ef', darkcolor='#d9e3ef')
        style.map('TCombobox', fieldbackground=[('readonly', '#f3f6fa')])
        panel = ttk.Frame(root, padding=20)
        panel.pack(fill='both', expand=True)
        panel.columnconfigure(1, weight=1)
        panel.rowconfigure(1, weight=1)
        ttk.Label(panel, text='Голосовой ассистент', style='Header.TLabel').grid(
            row=0, columnspan=2, sticky='w', pady=(0, 15),
        )

        settings = ttk.Frame(panel, padding=16, style='Card.TFrame')
        settings.grid(row=1, column=0, sticky='nsw', padx=(0, 12))
        settings.columnconfigure(0, weight=1)
        settings.columnconfigure(1, weight=1)
        ttk.Label(settings, text='Аудиоустройства', style='Section.TLabel').grid(row=0, columnspan=2, sticky='w')
        self.inputs = self.devices(settings, 1, 'Микрофон')
        self.outputs = self.devices(settings, 3, 'Динамик')
        ttk.Button(settings, text='Обновить', command=self.refresh).grid(row=5, column=0, sticky='ew', pady=(0, 10))
        self.sound_test = ttk.Button(settings, text='Проверить звук', command=self.test_sound)
        self.sound_test.grid(row=5, column=1, sticky='ew', padx=(8, 0), pady=(0, 10))

        ttk.Label(settings, text='Облачные сервисы', style='Section.TLabel').grid(row=6, columnspan=2, sticky='w')
        self.provider = self.devices(settings, 7, 'Нейросеть')
        self.provider.configure(values=PROVIDERS)
        self.provider.current(0)
        self.yandex_key = self.setting_entry(settings, 9, 'API-ключ Яндекса', secret=True)
        self.folder = self.setting_entry(settings, 11, 'ID каталога Яндекса')
        self.giga_key = self.setting_entry(settings, 13, 'Ключ GigaChat', secret=True)
        self.scope = self.devices(settings, 15, 'Тип доступа GigaChat')
        self.scope.configure(values=SCOPES)
        self.scope.current(0)
        ttk.Button(settings, text='Сохранить', command=self.save_key).grid(row=17, column=0, sticky='ew')
        ttk.Button(settings, text='Удалить ключи', command=self.delete_key).grid(row=17, column=1, padx=(8, 0), sticky='ew')

        chat = ttk.Frame(panel, padding=16, style='Card.TFrame')
        chat.grid(row=1, column=1, sticky='nsew')
        chat.columnconfigure(0, weight=1)
        chat.rowconfigure(1, weight=1)
        ttk.Label(chat, text='Диалог', style='Section.TLabel').grid(row=0, column=0, sticky='w', pady=(0, 8))
        ttk.Label(chat, text='Голос: Алёна · SpeechKit', style='Hint.TLabel').grid(row=0, column=1, sticky='e', pady=(0, 8))
        transcript = ttk.Frame(chat, style='Card.TFrame')
        transcript.grid(row=1, columnspan=2, sticky='nsew')
        self.log = tk.Text(transcript, wrap='word', state='disabled', relief='flat', background='#f3f6fa',
                           foreground=ink, padx=14, pady=12, font=('DejaVu Sans', 11), height=7, width=35)
        self.log.tag_configure('author', foreground=accent, font=('DejaVu Sans', 10, 'bold'))
        scrollbar = ttk.Scrollbar(transcript, orient='vertical', command=self.log.yview)
        self.log.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side='right', fill='y')
        self.log.pack(side='left', fill='both', expand=True)
        self.prompt = ttk.Entry(chat)
        self.prompt.grid(row=2, column=0, sticky='ew', pady=(10, 4))
        self.prompt.bind('<Return>', lambda _event: self.start(False))
        self.send = ttk.Button(chat, text='Отправить', command=lambda: self.start(False))
        self.send.grid(row=2, column=1, sticky='ew', padx=(8, 0), pady=(10, 4))
        controls = ttk.Frame(chat, style='Card.TFrame')
        controls.grid(row=3, columnspan=2, sticky='ew', pady=6)
        self.record = ttk.Button(controls, text='Записать вопрос', style='Primary.TButton', command=lambda: self.start(True))
        self.record.pack(side='left')
        self.finish = ttk.Button(controls, text='Закончить запись', command=self.finish_recording, state='disabled')
        self.finish.pack(side='left', padx=8)
        self.status = tk.StringVar()
        ttk.Label(chat, textvariable=self.status, wraplength=480, style='Hint.TLabel').grid(
            row=4, columnspan=2, sticky='w',
        )
        self.refresh()
        self.restore_key()
        root.after(100, self.poll)

    def devices(self, panel, row, label):
        ttk.Label(panel, text=label).grid(row=row, columnspan=2, sticky='w', pady=(3, 1))
        combo = ttk.Combobox(panel, state='readonly', width=27)
        combo.grid(row=row + 1, columnspan=2, sticky='ew', pady=(0, 4))
        return combo

    def setting_entry(self, panel, row, label, *, secret=False):
        ttk.Label(panel, text=label).grid(row=row, columnspan=2, sticky='w', pady=(3, 1))
        value = tk.StringVar()
        ttk.Entry(panel, textvariable=value, show='*' if secret else '').grid(row=row + 1, columnspan=2, sticky='ew', pady=(0, 4))
        return value

    def refresh(self):
        import pulsectl

        default = {'По умолчанию': None}
        try:
            with pulsectl.Pulse('Voice Assistant', connect=False) as pulse:
                pulse.connect(timeout=1)
                devices = (
                    [source for source in pulse.source_list() if source.monitor_of_sink == 4294967295],
                    pulse.sink_list(),
                )
            message = 'Готово. Для JBL GO выберите подключённую колонку в списке динамиков.'
        except (pulsectl.PulseError, OSError):
            devices = ([], [])
            message = 'Аудиосистема недоступна. После подключения устройства нажмите «Обновить».'
        self.device_names = []
        for combo, items in zip((self.inputs, self.outputs), devices):
            selected = combo.get()
            mapping = default | {f'{item.description} [{item.name}]': item.name for item in items}
            combo.configure(values=list(mapping))
            combo.set(selected if selected in mapping else next(iter(mapping)))
            self.device_names.append(mapping)
        self.status.set(message)

    def settings(self):
        return Settings(self.provider.get(), self.yandex_key.get().strip(), self.folder.get().strip(),
                        self.giga_key.get().strip(), self.scope.get())

    def restore_key(self):
        try:
            with keyring() as collection:
                if collection.is_locked():
                    return
                item = next(collection.search_items(KEY_ATTRS), None)
                if item is not None and not item.is_locked():
                    settings = Settings(**json.loads(item.get_secret()))
                    for widget, value in zip(
                        (self.provider, self.yandex_key, self.folder, self.giga_key, self.scope),
                        (settings.provider, settings.yandex_key, settings.folder, settings.giga_key, settings.scope),
                    ):
                        widget.set(value)
                elif item is None:
                    legacy = next(collection.search_items(LEGACY_KEY_ATTRS), None)
                    if legacy is not None and not legacy.is_locked():
                        self.giga_key.set(legacy.get_secret().decode('ascii'))
                        old_scope = legacy.get_attributes().get('scope')
                        if old_scope in SCOPES:
                            self.scope.set(old_scope)
        except Exception:
            pass

    def save_key(self):
        try:
            secret = json.dumps(asdict(self.settings())).encode()
            with keyring() as collection:
                if collection.is_locked():
                    collection.unlock()
                collection.create_item('Голосовой ассистент — настройки облака', KEY_ATTRS, secret, replace=True)
            self.status.set('Настройки сохранены в системной связке ключей.')
        except Exception:
            self.status.set('Не удалось сохранить настройки. Они доступны в этом сеансе.')

    def delete_key(self):
        self.yandex_key.set('')
        self.giga_key.set('')
        # Write empty credentials so an older installation's GigaChat key is not imported again.
        self.save_key()
        if self.status.get() == 'Настройки сохранены в системной связке ключей.':
            self.status.set('Ключи удалены из настроек этой версии.')

    def show_error(self, message):
        self.status.set(message)
        self.append(f'Ошибка\n{message}')

    def validate_settings(self, settings, *, voice):
        if (voice or settings.provider == 'YandexGPT' or settings.yandex_key) and not re.fullmatch(
            r'[A-Za-z0-9._+/=-]+', settings.yandex_key
        ):
            self.show_error('Введите API-ключ сервисного аккаунта Яндекс Облака.')
            return False
        if settings.provider == 'YandexGPT' and not re.fullmatch(r'[a-z0-9]+', settings.folder):
            self.show_error('Введите ID каталога Яндекс Облака.')
            return False
        if settings.provider == 'GigaChat' and not re.fullmatch(r'[A-Za-z0-9+/=_-]+', settings.giga_key):
            self.show_error('Введите ключ авторизации GigaChat.')
            return False
        return True

    def post(self, kind, value=None):
        self.events.put((kind, value))

    def append(self, text):
        self.log.configure(state='normal')
        author, _, message = text.partition('\n')
        self.log.insert('end', author + '\n', 'author')
        self.log.insert('end', message + '\n\n')
        self.log.see('end')
        self.log.configure(state='disabled')

    def begin(self, status, target):
        self.busy = True
        self.status.set(status)
        for button in (self.record, self.send, self.sound_test):
            button.configure(state='disabled')
        threading.Thread(target=self.worker, args=(target,), daemon=True).start()

    def worker(self, target):
        try:
            target()
            self.post('status', 'Готово.')
        except RuntimeError as exc:
            self.post('error', str(exc))
        except Exception:
            self.post('error', 'Ошибка обработки запроса.')
        finally:
            self.post('done')

    def finish_recording(self):
        self.stop.set()
        self.finish.configure(state='disabled')
        self.status.set('Распознаю вопрос…')

    def start(self, voice):
        if self.busy:
            return
        text = self.prompt.get().strip() if not voice else ''
        if not voice and not text:
            self.show_error('Введите вопрос или запишите его с микрофона.')
            return
        settings = self.settings()
        if not self.validate_settings(settings, voice=voice):
            return
        microphone = self.device_names[0].get(self.inputs.get())
        speaker = self.device_names[1].get(self.outputs.get())
        self.stop.clear()

        def run():
            question = text
            if voice:
                pcm = record_pcm(microphone, self.stop, lambda: self.post('recording'))
                self.post('recorded')
                self.post('status', 'SpeechKit распознаёт запись…')
                question = self.cloud.recognize(settings.yandex_key, pcm) if pcm else ''
            if not question:
                raise RuntimeError('Речь не распознана. Проверьте выбранный микрофон и повторите запись.')
            self.post('line', f'Вы\n{question}')
            self.post('status', f'Запрашиваю ответ {settings.provider}…')
            if settings.provider == 'YandexGPT':
                answer = self.cloud.yandex_answer(settings.yandex_key, settings.folder, question)
            else:
                if self.api is None:
                    self.api = GigaChat()
                answer = self.api.ask(settings.giga_key, settings.scope, question)
            self.post('line', f'Ассистент\n{answer}')
            if answer and settings.yandex_key:
                self.post('status', 'SpeechKit озвучивает ответ…')
                self.play(settings.yandex_key, answer, speaker)

        if not voice:
            self.prompt.delete(0, 'end')
        self.begin('Подключаю микрофон…' if voice else 'Запрашиваю ответ…', run)

    def play(self, key, text, speaker):
        pcm = self.cloud.synthesize(key, text)
        if pcm:
            with AudioStream(speaker, False, PLAYBACK_RATE) as playback:
                playback.play(pcm)

    def test_sound(self):
        key = self.yandex_key.get().strip()
        if not re.fullmatch(r'[A-Za-z0-9._+/=-]+', key):
            self.show_error('Для звуковой проверки введите API-ключ Яндекс Облака.')
            return
        speaker = self.device_names[1].get(self.outputs.get())
        self.begin('SpeechKit готовит проверку динамика…',
                   lambda: self.play(key, 'Проверка звука. Голосовой ассистент готов.', speaker))

    def poll(self):
        while not self.events.empty():
            kind, value = self.events.get_nowait()
            if kind == 'line':
                self.append(value)
            elif kind == 'error':
                self.show_error(value)
            elif kind == 'status':
                self.status.set(value)
            elif kind == 'recording':
                self.status.set(f'Говорите. Запись ограничена {MAX_SECONDS} секундами.')
                self.finish.configure(state='normal')
            elif kind == 'recorded':
                self.finish.configure(state='disabled')
            elif kind == 'done':
                self.busy = False
                self.finish.configure(state='disabled')
                for button in (self.record, self.send, self.sound_test):
                    button.configure(state='normal')
        self.root.after(100, self.poll)


if __name__ == '__main__':
    root = tk.Tk()
    app = App(root)
    if sys.argv[1:] == ['--check-gui']:
        root.after(500, root.destroy)
    root.mainloop()
