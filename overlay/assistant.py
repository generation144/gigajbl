from contextlib import contextmanager
import ctypes as C
import ctypes.util
import json
import os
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
from urllib.request import HTTPSHandler, HTTPRedirectHandler, Request, build_opener
from uuid import uuid4

ROOT = Path(__file__).resolve().parent
SCOPES = ('GIGACHAT_API_PERS', 'GIGACHAT_API_B2B', 'GIGACHAT_API_CORP')
KEY_ATTRS = {'application': 'org.local.VoiceAssistant', 'type': 'gigachat'}
RATE = 16000
MAX_SECONDS = 30
WAKE_WORDS = {'гига', 'гиго'}
WAKE_GRAMMAR = '["гига", "привет", "привет гига", "[unk]"]'
PLAYBACK_RATE = 24000

BG = '#19191e'
CARD = '#25242c'
TEXT = '#f1eff7'
MUTED = '#bbb6c7'
VIOLET = '#bfa5ff'
GREEN = '#8de8b0'
BORDER = '#3b354b'
FONT = 'DejaVu Sans'


@contextmanager
def keyring():
    import secretstorage

    with secretstorage.dbus_init() as connection:
        yield secretstorage.get_default_collection(connection)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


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
                {'role': 'system', 'content': 'Отвечай по-русски, кратко и по существу. Сначала дай прямой ответ на вопрос.'},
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


class Speech:
    recognition = None
    synthesis = None

    def recognizer(self, grammar=None):
        import vosk

        vosk.SetLogLevel(-1)
        if self.recognition is None:
            self.recognition = vosk.Model(str(ROOT / 'models/vosk-model-small-ru-0.22'))
        if grammar is not None:
            recognizer = vosk.KaldiRecognizer(self.recognition, RATE, grammar)
            recognizer.SetWords(True)
            return recognizer
        return vosk.KaldiRecognizer(self.recognition, RATE)

    @staticmethod
    def wake_question(text, keywords):
        words = text.split()
        if words[:1] == ['привет']:
            words.pop(0)
        if not words:
            return None
        if words[0] in WAKE_WORDS:
            return ' '.join(words[1:])
        if keywords and keywords[0]['word'] == 'привет':
            keywords = keywords[1:]
        if (words[0] in ('его', 'гиг', 'гигов', 'гигант') and keywords and keywords[0]['word'] == 'гига'
                and keywords[0]['conf'] >= 0.90):
            return ' '.join(words[1:])
        return None

    def wait_for_wake(self, device, stop, manual, ready):
        transcript = self.recognizer()
        wake = self.recognizer(WAKE_GRAMMAR)
        keywords = []
        if stop.is_set():
            return None
        with AudioStream(device, True, RATE) as stream:
            ready()
            while not stop.is_set():
                if manual.is_set():
                    manual.clear()
                    return '', False
                pcm = stream.read()
                if wake.AcceptWaveform(pcm):
                    keywords.extend(json.loads(wake.Result()).get('result', [])[:3 - len(keywords)])
                if transcript.AcceptWaveform(pcm):
                    text = json.loads(transcript.Result())['text']
                    keywords.extend(json.loads(wake.FinalResult()).get('result', [])[:3 - len(keywords)])
                    wake.Reset()
                    question = self.wake_question(text, keywords)
                    if question is not None:
                        return question, True
                    keywords.clear()
        return None

    def capture_question(self, device, stop, finish, ready):
        recognizer = self.recognizer()
        if stop.is_set():
            return ''
        with AudioStream(device, True, RATE) as stream:
            ready()
            started = time.monotonic()
            heard = False
            while not stop.is_set() and not finish.is_set():
                if recognizer.AcceptWaveform(stream.read()):
                    text = json.loads(recognizer.Result())['text']
                    if text:
                        return text
                elapsed = time.monotonic() - started
                if elapsed >= MAX_SECONDS:
                    break
                if not heard:
                    heard = bool(json.loads(recognizer.PartialResult())['partial'])
                    if not heard and elapsed >= 8:
                        break
        return json.loads(recognizer.FinalResult())['text']


    def speak(self, text):
        import torch
        from torch.package import PackageImporter

        if self.synthesis is None:
            torch.set_num_threads(min(4, os.cpu_count() or 1))
            self.synthesis = PackageImporter(str(ROOT / 'models/v4_ru.pt')).load_pickle('tts_models', 'model')
            self.synthesis.to(torch.device('cpu'))
        clean = re.sub(r'[*#`_<>]', '', text)
        words = re.sub(r'https?://\S+', 'ссылка', clean).split()
        chunks = []
        current = ''
        for word in words:
            if len(current) + len(word) + 1 > 220 and current:
                chunks.append(current)
                current = ''
            current = f'{current} {word[:220]}'.strip()
        if current:
            chunks.append(current)
        pcm = bytearray()
        for chunk in chunks:
            with torch.inference_mode():
                audio = self.synthesis.apply_tts(
                    text=chunk, speaker='xenia', sample_rate=24000, put_accent=True, put_yo=True,
                )
            pcm.extend(audio.clamp(-1, 1).mul(32767).to(torch.int16).cpu().numpy().tobytes())
        return bytes(pcm)


class App:
    def __init__(self, root, *, start_listening=True):
        self.root = root
        self.speech = Speech()
        self.api = None
        self.events = queue.Queue()
        self.stop = threading.Event()
        self.manual = threading.Event()
        self.finish = threading.Event()
        self.listening = start_listening
        self.session = None
        self.pending = None
        self.mode = 'paused'
        self.dialog = None
        self.transcript = []
        self.microphone = None
        self.speaker = None
        self.restore_preferences()
        self.read_devices()

        root.title('Гига')
        root.geometry('760x775')
        root.minsize(480, 610)
        root.configure(background=BG)
        for name in ('TkDefaultFont', 'TkTextFont', 'TkMenuFont'):
            font.nametofont(name).configure(family=FONT, size=10)
        root.option_add('*TCombobox*Listbox.background', CARD)
        root.option_add('*TCombobox*Listbox.foreground', TEXT)
        style = ttk.Style(root)
        style.theme_use('clam')
        style.configure('TFrame', background=BG)
        style.configure('TLabel', background=BG, foreground=TEXT, font=(FONT, 10))
        style.configure('Header.TLabel', font=(FONT, 13, 'bold'))
        style.configure('State.TLabel', font=(FONT, 16, 'bold'))
        style.configure('Accent.TLabel', foreground=GREEN)
        style.configure('Muted.TLabel', foreground=MUTED)
        style.configure('TButton', background=CARD, foreground=TEXT, padding=(12, 8), borderwidth=0)
        style.map('TButton', background=[('active', '#373340'), ('pressed', '#46385a')])
        style.configure('TEntry', fieldbackground=CARD, foreground=TEXT, insertcolor=TEXT, padding=6)
        style.configure('TCombobox', fieldbackground=CARD, foreground=TEXT, arrowcolor=TEXT, padding=5)
        style.map('TCombobox', fieldbackground=[('readonly', CARD)], foreground=[('readonly', TEXT)])
        style.configure('TSeparator', background=BORDER, bordercolor=BORDER)

        main = ttk.Frame(root, padding=(16, 10, 16, 12))
        main.pack(fill='both', expand=True)
        main.columnconfigure(0, weight=1)
        main.rowconfigure(1, weight=1)
        top = ttk.Frame(main)
        top.grid(row=0, column=0, sticky='ew')
        logo = tk.Canvas(top, width=22, height=28, background=BG, highlightthickness=0)
        logo.pack(side='left', padx=(0, 7))
        for x, height in zip((3, 7, 11, 15, 19), (7, 12, 17, 12, 7)):
            logo.create_line(x, 14 - height / 2, x, 14 + height / 2, width=2, fill=VIOLET, capstyle='round')
        ttk.Label(top, text='Гига', style='Header.TLabel').pack(side='left')
        ttk.Button(top, text='Настройки', command=self.open_settings).pack(side='right')

        self.orb = tk.Canvas(main, background=BG, highlightthickness=0, height=300, cursor='hand2')
        self.orb.grid(row=1, column=0, sticky='nsew', pady=(8, 0))
        self.orb.bind('<Configure>', self.draw_orb)
        self.orb.bind('<Button-1>', self.orb_clicked)
        self.state = tk.StringVar()
        self.hint = tk.StringVar()
        ttk.Label(main, textvariable=self.state, style='State.TLabel', anchor='center').grid(
            row=2, column=0, sticky='ew', pady=(3, 8),
        )
        ttk.Label(main, textvariable=self.hint, style='Muted.TLabel', anchor='center', justify='center', wraplength=440).grid(
            row=3, column=0, sticky='ew', pady=(0, 18),
        )
        ttk.Separator(main).grid(row=4, column=0, sticky='ew', pady=(0, 10))
        rows = ttk.Frame(main)
        rows.grid(row=5, column=0, sticky='ew')
        rows.columnconfigure(1, weight=1)
        self.mic_name = tk.StringVar()
        self.speaker_name = tk.StringVar()
        self.connection = tk.StringVar(value='Ожидает запроса' if self.key else 'Нужен ключ')
        for row, (label, value) in enumerate((
            ('Нейросеть', 'GigaChat'), ('Микрофон', self.mic_name), ('Динамик', self.speaker_name), ('Подключение', self.connection),
        )):
            ttk.Label(rows, text=label).grid(row=row, column=0, sticky='w', pady=4)
            kwargs = {'text': value} if isinstance(value, str) else {'textvariable': value}
            ttk.Label(rows, **kwargs, style='Accent.TLabel', wraplength=320, justify='right').grid(
                row=row, column=1, sticky='e', pady=4,
            )
        actions = ttk.Frame(main)
        actions.grid(row=6, column=0, sticky='ew', pady=(11, 0))
        self.mic_button = ttk.Button(actions, command=self.toggle_mic)
        self.mic_button.pack(side='left', fill='x', expand=True)
        ttk.Button(actions, text='Диалог', command=self.open_dialog).pack(side='right', padx=(8, 0))

        self.update_devices()
        self.set_mode('starting' if self.listening else 'paused')
        root.after(100, self.poll)
        if self.listening:
            root.after(100, self.start_session)

    def set_mode(self, mode, detail=None):
        self.mode = mode
        title, hint = {
            'starting': ('Подключаю микрофон', 'Загружаю локальное распознавание'),
            'waiting': ('Слушаю вас', 'Скажите «Гига» или «Привет, Гига»'),
            'recording': ('Говорите', 'После паузы отправлю вопрос. Нажмите на круг, чтобы закончить.'),
            'working': ('Готовлю ответ', 'Отправляю вопрос в GigaChat'),
            'speaking': ('Отвечаю', 'Прослушивание продолжится после ответа'),
            'paused': ('Микрофон выключен', 'Нажмите на круг или включите микрофон внизу'),
            'settings': ('Микрофон на паузе', 'Закройте настройки, чтобы продолжить'),
            'error': ('Не удалось продолжить', 'Проверьте настройки и попробуйте снова'),
        }[mode]
        self.state.set(title)
        self.hint.set(detail or hint)
        self.mic_button.configure(text='Отключить микрофон' if self.listening else 'Включить микрофон')
        self.draw_orb()

    def draw_orb(self, _event=None):
        self.orb.delete('all')
        width, height = self.orb.winfo_width(), self.orb.winfo_height()
        if min(width, height) < 20:
            return
        x, y = width / 2, height / 2
        limit = min(width * .36, height * .47)
        radius = max((value for value in (65, 80, 95, 110, 125, 140, 155, 173) if value <= limit), default=65)
        active = self.mode in ('waiting', 'recording', 'working', 'speaking')
        artwork = ('active' if active else 'idle', radius)
        if artwork != getattr(self, 'orb_artwork', None):
            variant, size = artwork
            self.orb_image = tk.PhotoImage(file=str(ROOT / 'orb' / f'{variant}-{size}.png'))
            self.orb_artwork = artwork
        self.orb.create_image(x, y, image=self.orb_image)

    def restore_preferences(self):
        self.key = ''
        self.scope = SCOPES[0]
        try:
            with keyring() as collection:
                if collection.is_locked():
                    return
                item = next(collection.search_items(KEY_ATTRS), None)
                if item is not None and not item.is_locked():
                    self.key = item.get_secret().decode('ascii')
                    fields = item.get_attributes()
                    if fields.get('scope') in SCOPES:
                        self.scope = fields['scope']
                    self.microphone = fields.get('microphone') or None
                    self.speaker = fields.get('speaker') or None
        except Exception:
            pass

    def save_preferences(self, key, scope, microphone, speaker):
        self.key, self.scope = key, scope
        self.microphone, self.speaker = microphone, speaker
        self.connection.set('Ожидает запроса' if key else 'Нужен ключ')
        self.update_devices()
        try:
            with keyring() as collection:
                if collection.is_locked():
                    collection.unlock()
                attrs = KEY_ATTRS | {
                    'scope': scope, 'microphone': microphone or '', 'speaker': speaker or '',
                }
                item = next(collection.search_items(KEY_ATTRS), None)
                if item is None:
                    collection.create_item('Ключ GigaChat', attrs, key.encode('ascii'), replace=True)
                else:
                    if item.is_locked():
                        item.unlock()
                    item.set_secret(key.encode('ascii'))
                    item.set_attributes(attrs)
            return 'Настройки сохранены.'
        except Exception:
            return 'Связка ключей недоступна. Настройки действуют в этом сеансе.'

    def read_devices(self):
        import pulsectl

        self.devices = [{'По умолчанию': None}, {'По умолчанию': None}]
        try:
            with pulsectl.Pulse('Giga voice assistant', connect=False) as pulse:
                pulse.connect(timeout=1)
                devices = ([src for src in pulse.source_list() if src.monitor_of_sink == 4294967295], pulse.sink_list())
            for mapping, items in zip(self.devices, devices):
                for device in items:
                    label = device.description
                    if label in mapping:
                        label = f'{label} [{device.name}]'
                    mapping[label] = device.name
        except (pulsectl.PulseError, OSError):
            pass

    def update_devices(self):
        for value, name, mapping in zip((self.microphone, self.speaker), (self.mic_name, self.speaker_name), self.devices):
            name.set(next((label for label, device in mapping.items() if device == value), 'По умолчанию'))

    def start_session(self):
        if self.session is not None or not self.listening or self.dialog == 'settings' or self.pending:
            return
        self.stop = threading.Event()
        self.manual.clear()
        self.finish.clear()
        self.set_mode('starting')
        snapshot = (self.key, self.scope, self.microphone, self.speaker, self.stop)
        self.session = threading.Thread(target=self.listen_loop, args=snapshot, daemon=True)
        self.session.start()

    def post(self, kind, value=None):
        self.events.put((kind, value))

    def local_play(self, speaker, pcm):
        if pcm:
            with AudioStream(speaker, False, PLAYBACK_RATE) as output:
                output.play(pcm)

    def listen_loop(self, key, scope, microphone, speaker, stop):
        try:
            while not stop.is_set():
                wake = self.speech.wait_for_wake(microphone, stop, self.manual, lambda: self.post('mode', 'waiting'))
                if wake is None or stop.is_set():
                    break
                question, activated = wake
                if not question:
                    self.finish.clear()
                    if activated:
                        try:
                            self.local_play(speaker, (ROOT / 'ready.pcm').read_bytes())
                            stop.wait(.18)
                        except RuntimeError as exc:
                            self.post('line', ('Динамик', str(exc)))
                    question = self.speech.capture_question(
                        microphone, stop, self.finish, lambda: self.post('mode', 'recording'),
                    )
                if stop.is_set():
                    break
                if question:
                    self.answer(key, scope, speaker, question, stop)
        except RuntimeError as exc:
            self.post('fatal', str(exc))
        except Exception:
            self.post('fatal', 'Не удалось запустить локальное распознавание.')
        finally:
            self.post('done')

    def answer(self, key, scope, speaker, question, stop):
        self.post('line', ('Вы', question))
        if not key:
            message = 'Укажите ключ GigaChat в настройках.'
            self.post('line', ('Настройка', message))
            self.post('connection', 'Нужен ключ')
            if not stop.is_set():
                self.local_play(speaker, (ROOT / 'configure.pcm').read_bytes())
            return
        self.post('mode', 'working')
        try:
            if self.api is None:
                self.api = GigaChat()
            reply = self.api.ask(key, scope, question)
        except (RuntimeError, ValueError, KeyError, IndexError, TypeError) as exc:
            message = str(exc) if isinstance(exc, RuntimeError) else 'Не удалось прочитать ответ GigaChat.'
            self.post('line', ('GigaChat', message))
            self.post('connection', message)
            return
        self.post('line', ('Гига', reply))
        self.post('connection', 'Активно')
        if not stop.is_set():
            self.post('mode', 'speaking')
            pcm = self.speech.speak(reply)
            if not stop.is_set():
                try:
                    self.local_play(speaker, pcm)
                    stop.wait(.25)
                except RuntimeError as exc:
                    self.post('line', ('Динамик', str(exc)))
                    self.post('connection', str(exc))

    def toggle_mic(self):
        self.listening = not self.listening
        if self.listening:
            self.start_session()
        else:
            self.stop.set()
            self.set_mode('paused')

    def orb_clicked(self, _event=None):
        if self.mode == 'waiting':
            self.manual.set()
        elif self.mode == 'recording':
            self.finish.set()
        elif not self.listening:
            self.toggle_mic()

    def popup(self, title):
        popup = tk.Toplevel(self.root)
        popup.title(title)
        popup.transient(self.root)
        popup.configure(background=BG)
        content = ttk.Frame(popup, padding=18)
        content.pack(fill='both', expand=True)
        return popup, content

    def open_settings(self):
        if getattr(self, 'settings_window', None) and self.settings_window.winfo_exists():
            self.settings_window.lift()
            return
        self.dialog = 'settings'
        self.stop.set()
        self.set_mode('settings')
        self.read_devices()
        popup, content = self.popup('Настройки Гиги')
        self.settings_window = popup
        content.columnconfigure(1, weight=1)
        popup.minsize(500, 300)
        key = tk.StringVar(value=self.key)
        selectors = []
        for row, (label, values, current) in enumerate((
            ('Микрофон', tuple(self.devices[0]), self.mic_name.get()),
            ('Динамик', tuple(self.devices[1]), self.speaker_name.get()),
            ('Тип доступа', SCOPES, self.scope),
        )):
            ttk.Label(content, text=label).grid(row=row, column=0, sticky='w', padx=(0, 14), pady=5)
            combo = ttk.Combobox(content, state='readonly', values=values, width=30)
            combo.grid(row=row, column=1, sticky='ew', pady=5)
            combo.set(current if current in values else values[0])
            selectors.append(combo)
        ttk.Label(content, text='Ключ GigaChat').grid(row=3, column=0, sticky='w', padx=(0, 14))
        ttk.Entry(content, textvariable=key, show='*').grid(row=3, column=1, sticky='ew', pady=5)
        status = tk.StringVar()
        ttk.Label(content, textvariable=status, wraplength=450, style='Muted.TLabel').grid(
            row=5, columnspan=2, sticky='w', pady=(9, 0),
        )

        def refresh():
            self.read_devices()
            for combo, mapping in zip(selectors, self.devices):
                old = combo.get()
                combo.configure(values=tuple(mapping))
                combo.set(old if old in mapping else next(iter(mapping)))

        def save():
            value = key.get().strip()
            if value and not re.fullmatch(r'[A-Za-z0-9+/=_-]+', value):
                status.set('Вставьте ключ авторизации GigaChat.')
                return
            message = self.save_preferences(
                value, selectors[2].get(), self.devices[0][selectors[0].get()], self.devices[1][selectors[1].get()],
            )
            status.set(message)

        def test():
            device = self.devices[1][selectors[1].get()]
            self.queue_task(lambda: self.local_play(device, (ROOT / 'ready.pcm').read_bytes()))

        def close():
            self.dialog = None
            popup.destroy()
            if self.listening:
                self.set_mode('starting')
                self.start_session()
            else:
                self.set_mode('paused')

        buttons = ttk.Frame(content)
        buttons.grid(row=4, columnspan=2, sticky='ew', pady=(8, 0))
        ttk.Button(buttons, text='Обновить', command=refresh).pack(side='left')
        ttk.Button(buttons, text='Проверить динамик', command=test).pack(side='left', padx=8)
        ttk.Button(buttons, text='Сохранить', command=save).pack(side='right')
        popup.protocol('WM_DELETE_WINDOW', close)

    def open_dialog(self):
        if getattr(self, 'dialog_window', None) and self.dialog_window.winfo_exists():
            self.dialog_window.lift()
            return
        popup, content = self.popup('Диалог с Гигой')
        self.dialog_window = popup
        popup.geometry('610x420')
        content.rowconfigure(0, weight=1)
        content.columnconfigure(0, weight=1)
        self.log = tk.Text(content, height=9, wrap='word', background=CARD, foreground=TEXT,
                           relief='flat', font=(FONT, 11), padx=12, pady=10)
        scrollbar = ttk.Scrollbar(content, orient='vertical', command=self.log.yview)
        scrollbar.grid(row=0, column=1, sticky='ns')
        self.log.configure(yscrollcommand=scrollbar.set)
        self.log.grid(row=0, column=0, sticky='nsew')
        for author, message in self.transcript:
            self.log.insert('end', f'{author}\n{message}\n\n')
        self.log.configure(state='disabled')
        entry = ttk.Entry(content)
        entry.grid(row=1, column=0, sticky='ew', pady=(8, 0))

        def send(_event=None):
            question = entry.get().strip()
            if question and not self.pending:
                key, scope, speaker = self.key, self.scope, self.speaker
                entry.delete(0, 'end')
                self.queue_task(lambda: self.answer(key, scope, speaker, question, threading.Event()))

        entry.bind('<Return>', send)
        ttk.Button(content, text='Отправить', command=send).grid(row=1, column=1, pady=(8, 0), padx=(8, 0))
        entry.focus_set()

    def queue_task(self, action):
        if self.pending:
            return
        self.pending = action
        self.stop.set()
        if self.session is None:
            self.next_session()

    def next_session(self):
        self.session = None
        if self.pending:
            action, self.pending = self.pending, None

            def work():
                try:
                    action()
                except Exception as exc:
                    message = str(exc) if isinstance(exc, RuntimeError) else 'Не удалось выполнить запрос.'
                    self.post('line', ('Ошибка', message))
                    self.post('connection', message)
                finally:
                    self.post('done')

            self.session = threading.Thread(target=work, daemon=True)
            self.session.start()
        elif self.dialog == 'settings':
            self.set_mode('settings')
        elif self.listening:
            self.start_session()
        elif self.mode != 'error':
            self.set_mode('paused')

    def poll(self):
        while not self.events.empty():
            kind, value = self.events.get_nowait()
            if kind == 'line':
                self.transcript.append(value)
                if len(self.transcript) > 200:
                    self.transcript.pop(0)
                if getattr(self, 'log', None) and self.log.winfo_exists():
                    author, message = value
                    self.log.configure(state='normal')
                    self.log.insert('end', f'{author}\n{message}\n\n')
                    self.log.see('end')
                    self.log.configure(state='disabled')
            elif kind == 'connection':
                self.connection.set(value)
            elif kind == 'mode' and self.dialog != 'settings':
                if self.listening or value in ('working', 'speaking'):
                    self.set_mode(value)
            elif kind == 'fatal':
                self.listening = False
                self.set_mode('error', value)
            elif kind == 'done':
                self.next_session()
        self.root.after(70, self.poll)


if __name__ == '__main__':
    root = tk.Tk()
    checking = sys.argv[1:] == ['--check-gui']
    app = App(root, start_listening=not checking)
    if checking:
        root.after(500, root.destroy)
    root.mainloop()
