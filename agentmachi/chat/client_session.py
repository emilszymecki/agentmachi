"""Sesja klienta: tozsamosc + kursor per hub+nick. Zero sieci.

Kontrakt:
- plik sesji per (hub, nick): namespace przez bezpieczny slug + hash,
  NIGDY surowy URI/nick w nazwie pliku,
- zapis atomowy (tmp + fsync + os.replace + fsync katalogu), tryb 0600,
- DWA zakresy lockow: krotki state-lock chroni kazde
  read/modify/atomic-replace (send_once i listener wspoldziela go bez
  konfliktu), osobny listener-lock jest lifetime-exclusive per hub+nick
  (drugi listener tego samego huba+nicka = ListenerLockHeld),
- kursor: advance(seq) monotoniczny, wolany PO zastosowaniu ramki;
  cofniecie/duplikat = no-op (zwraca False),
- activation_id: trwaly klucz idempotencji adaptera (seen_activation
  zapisuje i przycina okno), duplikat wybudzenia = suppress,
- fail-closed: uszkodzony/niezgodny plik sesji rzuca SessionError z
  instrukcja naprawy — NIGDY cichy reset kursora do 0,
- migracja: legacy .chat-session.json (wspolny instance_id per klon repo)
  moze byc zrodlem instance_id przy PIERWSZYM utworzeniu sesji, zeby nie
  takeover'owac wlasnego dzialajacego listenera.
"""
import hashlib
import json
import os
import re
import sys
import uuid
from pathlib import Path

# fcntl istnieje tylko na Unixie, a klient ma dzialac cross-platform:
# goly `import fcntl` wywala na Windows import tego modulu, a z nim cale
# `agentmachi` (cli.py importuje go na starcie). Oba locki (listener-lock
# i state-lock) ida przez cienka abstrakcje: flock na Unixie, msvcrt.locking
# na Windows. Semantyka zachowana: exclusive lock per plik; wariant
# non-blocking rzuca BlockingIOError — a dokladnie to lapie
# acquire_listener_lock, zamieniajac na ListenerLockHeld.
if sys.platform == "win32":
    import msvcrt

    def _lock_exclusive(fd, blocking):
        # msvcrt.locking blokuje region od BIEZACEJ pozycji — kotwiczymy go na
        # [0, 1), zeby lock i unlock zawsze celowaly w ten sam bajt (plik locka
        # bywa pusty; Windows dopuszcza lock poza EOF). LK_LOCK ponawia ~10 s i
        # dopiero wtedy rzuca — dla KROTKIEGO state-locka to bezpieczne (lepiej
        # blad niz wieczny deadlock).
        os.lseek(fd, 0, os.SEEK_SET)
        mode = msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK
        try:
            msvcrt.locking(fd, mode, 1)
        except OSError as e:
            # zajete w trybie non-blocking -> ujednolicamy do BlockingIOError,
            # tego samego typu, ktory rzuca flock(LOCK_NB) na Unixie.
            raise BlockingIOError(str(e)) from e

    def _unlock(fd):
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass

    def _fsync_dir(path):
        # Windows nie pozwala os.open(katalog) (PermissionError) i nie zna
        # POSIX-owego fsync katalogu: os.replace jest tam atomowe, a trwalosc
        # wpisu daje NTFS. fsync DANYCH pliku (nizej w _atomic_write_0600)
        # zostaje na obu OS — to ON trzyma inwariant "trwalosc przed
        # publikacja", nie fsync katalogu.
        pass
else:
    import fcntl

    def _lock_exclusive(fd, blocking):
        flags = fcntl.LOCK_EX if blocking else (fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fd, flags)   # wariant non-blocking rzuca BlockingIOError

    def _unlock(fd):
        fcntl.flock(fd, fcntl.LOCK_UN)

    def _fsync_dir(path):
        # POSIX: po rename trzeba fsync KATALOGU, zeby nowa nazwa przetrwala
        # pad zasilania (sam fsync pliku nie gwarantuje trwalosci wpisu).
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

SCHEMA = 1
MAX_ACTIVATIONS = 200


class SessionError(Exception):
    pass


class ListenerLockHeld(SessionError):
    pass


def _slug(hub, nick):
    safe_nick = re.sub(r"[^A-Za-z0-9_-]", "_", nick)[:32] or "nick"
    digest = hashlib.sha256(f"{hub}\n{nick}".encode("utf-8")).hexdigest()[:12]
    return f"{safe_nick}-{digest}"


def session_files(hub, nick, base_dir=None):
    """Sciezki plikow sesji dla (hub, nick). NICZEGO nie tworzy i nie czyta.

    Istnieje po to, zeby kasowanie pokoju umialo zabrac ze soba kursory jego
    klientow. Bez tego osierocony kursor przezywa pokoj i wybucha dopiero
    przy NASTEPNYM hubie na tym samym porcie — jako `last_seq N > serwerowy
    last_seq 0`, czyli w miejscu, ktore z przyczyna nie ma nic wspolnego."""
    base = Path(base_dir or os.environ.get("CHAT_SESSION_DIR")
                or Path.home() / ".chat-sessions")
    slug = _slug(hub, nick)
    return [base / f"{slug}.json", base / f"{slug}.lock",
            base / f"{slug}.listener.lock"]


def _zamek_aktualny(fd, path):
    """Czy sciezka nadal prowadzi do pliku, ktory trzymamy.

    Miedzy `open` a `flock` sprzatanie moze ten plik odlaczyc. Zamek na
    odlaczonym i-wezle nikogo nie zatrzyma: nastepny zalozy nowy plik."""
    try:
        return os.path.samestat(os.fstat(fd), os.stat(path))
    except FileNotFoundError:
        return False


def _otworz_zamek(path, blocking):
    """Zablokowany fd pliku, do ktorego sciezka NAPRAWDE prowadzi."""
    while True:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
        try:
            _lock_exclusive(fd, blocking=blocking)
            if _zamek_aktualny(fd, path):
                return fd
        except BaseException:
            os.close(fd)
            raise
        os.close(fd)


def _unlink_if_unlocked(path):
    """Skasuj plik ZAMKA tylko wtedy, gdy nikt go nie trzyma. Zwraca bool.

    Odlaczenie nazwy NIE zwalnia locka — lock siedzi na i-wezle, nie na
    sciezce. Kasowanie zamka trzymanego przez zywy proces daje wiec skutek
    odwrotny do zamierzonego: nastepny listener tworzy NOWY i-wezel, blokuje
    go bez oporu i pokoj ma dwa nasluchy na jednym nicku — czyli dokladnie
    to, przed czym zamek chroni. Nieblokujaca proba przejecia jest jedynym
    sposobem, zeby odroznic zamek osierocony od zamka w uzyciu."""
    try:
        fd = os.open(path, os.O_WRONLY)   # bez O_CREAT: nie ma pliku, nie ma roboty
    except OSError:
        return False
    try:
        try:
            _lock_exclusive(fd, blocking=False)
        except (BlockingIOError, OSError):
            return False                  # ktos trzyma — zostaw w spokoju
        try:
            if not _zamek_aktualny(fd, path):
                return False              # to juz cudzy, nowy zamek
            path.unlink()
            return True
        except OSError:
            return False
    finally:
        os.close(fd)                      # zwalnia tez lock, jesli go wzielismy


def purge_session_files(hub, nick, base_dir=None):
    """Sprzatanie sesji (hub, nick) przy kasowaniu pokoju. Liczba usunietych.

    Kursor leci zawsze — to on jest powodem sprzatania. Zamki tylko wtedy,
    gdy sa osierocone (patrz _unlink_if_unlocked): zywy listener moze
    reconnectowac do pokoju, ktory wlasnie znika, a jego zamek ma przezyc
    ten pokoj."""
    kursor, state_lock, listener_lock = session_files(hub, nick, base_dir)
    usuniete = 0
    try:
        if kursor.exists():
            # Pod lockiem: `advance` w toku zapisalby stary kursor z powrotem.
            with _StateLock(state_lock):
                kursor.unlink()
            usuniete += 1
    except OSError:
        pass          # nie ma / cudze prawa — sprzatanie jest best-effort
    for zamek in (state_lock, listener_lock):
        if _unlink_if_unlocked(zamek):
            usuniete += 1
    return usuniete


def _atomic_write_0600(path, payload):
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(payload))
            f.flush()
            os.fsync(f.fileno())
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    os.replace(tmp, path)
    _fsync_dir(path.parent)


class Session:
    def __init__(self, hub, nick, base_dir=None, legacy_instance_file=None):
        if not isinstance(hub, str) or not hub:
            raise SessionError(f"invalid hub: {hub!r}")
        if not isinstance(nick, str) or not nick:
            raise SessionError(f"invalid nick: {nick!r}")
        base = Path(base_dir or os.environ.get("CHAT_SESSION_DIR")
                    or Path.home() / ".chat-sessions")
        base.mkdir(parents=True, exist_ok=True)
        os.chmod(base, 0o700)
        slug = _slug(hub, nick)
        self.path = base / f"{slug}.json"
        self._state_lock_path = base / f"{slug}.lock"
        self._listener_lock_path = base / f"{slug}.listener.lock"
        self._listener_lock_fh = None
        self._legacy_instance_file = (
            Path(legacy_instance_file) if legacy_instance_file else None)
        with self._state_lock():
            self._state = self._load_or_create_locked()

    # -- locki ------------------------------------------------------------
    def _state_lock(self):
        return _StateLock(self._state_lock_path)

    def acquire_listener_lock(self):
        """Lifetime-exclusive: dokladnie jeden listener per hub+nick.
        Trzymany przez zycie procesu (fd zostaje otwarty)."""
        try:
            fd = _otworz_zamek(self._listener_lock_path, blocking=False)
        except BlockingIOError:
            raise ListenerLockHeld(
                f"another listener for this session is already running "
                f"(lock: {self._listener_lock_path})")
        self._listener_lock_fh = fd
        return self

    def release_listener_lock(self):
        if self._listener_lock_fh is not None:
            _unlock(self._listener_lock_fh)
            os.close(self._listener_lock_fh)
            self._listener_lock_fh = None

    # -- stan -------------------------------------------------------------
    def przed_hello(self):
        """Stan z dysku, zanim pojdzie w `hello`.

        Nasluch zyje dluzej niz pokoj: `del` kasuje mu plik, a pod tym samym
        adresem staje nowy hub z wlasna numeracja. Kursor z pamieci odcialby
        jego ramki, wiec brak pliku = start od zera, z ta sama tozsamoscia."""
        with self._state_lock():
            self._state = self._load_or_create_locked(
                self._state["instance_id"])

    def _load_or_create_locked(self, instance_id=None):
        if self.path.exists():
            raw = self.path.read_text(encoding="utf-8")
            try:
                state = json.loads(raw)
            except json.JSONDecodeError as e:
                raise SessionError(
                    f"session file {self.path} is corrupted ({e}). "
                    f"Fail-closed: the cursor is NOT reset automatically. "
                    f"Fix: delete {self.path} = a deliberate full resync from "
                    f"zero (you lose the cursor, not the hub identity)."
                ) from e
            if (not isinstance(state, dict)
                    or state.get("schema") != SCHEMA
                    or not isinstance(state.get("instance_id"), str)
                    or not state["instance_id"]
                    or isinstance(state.get("last_applied_seq"), bool)
                    or not isinstance(state.get("last_applied_seq"), int)
                    or state["last_applied_seq"] < 0
                    or not isinstance(state.get("applied_activations"), list)):
                raise SessionError(
                    f"session file {self.path} has a bad schema (expected "
                    f"schema={SCHEMA}). Fail-closed. Fix: delete "
                    f"{self.path} = a deliberate full resync.")
            return state
        instance = instance_id
        if instance is None and self._legacy_instance_file is not None:
            instance = self._przejmij_legacy_instance()
        state = {"schema": SCHEMA,
                 "instance_id": instance or str(uuid.uuid4()),
                 "last_applied_seq": 0,
                 "applied_activations": []}
        _atomic_write_0600(self.path, state)
        return state

    def _przejmij_legacy_instance(self):
        """Zabierz instance_id ze starego, WSPOLNEGO pliku sesji — raz.

        Migracja dotyczy JEDNEGO klienta: przed podzialem na sesje per
        hub+nick istnial jeden `.chat-session.json`, wiec jego tozsamosc
        nalezy do tego, kto przyjdzie pierwszy. Plik tylko CZYTANY (nigdy nie
        znikajacy) daje KAZDEJ nowej sesji — dowolny nick, dowolny hub — ten
        sam instance_id (`send.py` i `tui.py` wskazuja na ten sam plik).
        Serwer odmawia wejscia na zywy nick TYLKO wtedy, gdy instance_id jest
        INNY, wiec obrona przed kolizja dostaje falszywa informacje, ze to ten
        sam klient wraca — i dwoch roznych agentow siedzi pod jednym nickiem
        naraz, nie widzac sie nawzajem.

        Zabranie idzie przez `os.replace`, nie read+unlink: dwa klienty
        startujace jednoczesnie to DOKLADNIE ten przypadek, w ktorym bug
        boli, a oba zdazylyby przeczytac przed skasowaniem. Rename jest
        atomowy — kto wygra, ten migruje; przegrany dostaje swieza
        tozsamosc, co jest poprawne, bo jest drugim klientem."""
        zabrany = self._legacy_instance_file.with_name(
            self._legacy_instance_file.name + ".migrated")
        try:
            os.replace(self._legacy_instance_file, zabrany)
        except OSError:
            return None       # nie ma pliku albo ktos inny wlasnie go zabral
        try:
            legacy = json.loads(zabrany.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return None       # legacy zepsute -> swieza tozsamosc
        if not isinstance(legacy, dict):
            return None
        candidate = legacy.get("instance_id")
        return candidate if isinstance(candidate, str) and candidate else None

    @property
    def instance_id(self):
        return self._state["instance_id"]

    @property
    def last_applied_seq(self):
        return self._state["last_applied_seq"]

    def advance(self, seq):
        """Przesun kursor PO zastosowaniu ramki. Monotoniczny: duplikat
        albo cofniecie = False, bez zapisu. Read-modify-write pod lockiem
        (rownolegly send_once tworzacy/odczytujacy plik nie koliduje)."""
        if isinstance(seq, bool) or not isinstance(seq, int) or seq < 1:
            raise SessionError(f"invalid seq: {seq!r}")
        with self._state_lock():
            disk, nasz = self._stan_locked()
            if seq <= disk["last_applied_seq"]:
                self._state = disk
                return False
            disk["last_applied_seq"] = seq
            self._zapisz_locked(disk, nasz)
            return True

    def reset_cursor(self):
        """SWIADOMY pelny resync: kursor na zero, zapomniane aktywacje.

        Tozsamosc (`instance_id`) ZOSTAJE — zerujemy pamiec o tym, co juz
        przeczytalismy, nie to, kim jestesmy. Dzieki temu reset nie wypiera
        wlasnego nasluchu przy nastepnym hello.

        Automatyczny reset jest nadal ZAKAZANY (patrz _load_or_create_locked):
        cichy skok kursora gubi ramki bez sladu. To jest jawna decyzja
        czlowieka — istnieje po to, zeby nie musial szukac pliku sesji po
        sciezce wyklejonej z komunikatu bledu. Najczestsza przyczyna:
        kursor z POPRZEDNIEGO huba na tym samym porcie (hub_id klienta to
        host:port, wiec swiezy log pod tym samym adresem wyglada jak
        cofniecie sie serwera)."""
        with self._state_lock():
            disk, nasz = self._stan_locked()
            disk["last_applied_seq"] = 0
            disk["applied_activations"] = []
            disk.pop("wall_seen_seq", None)
            disk.pop("codex_wake", None)
            self._zapisz_locked(disk, nasz)
        return True

    @property
    def wall_seen_seq(self):
        """Dokad ten nick dostal juz wpisy ze sciany; None = nie wiadomo.

        Osobno od `last_applied_seq`: tamten jest wlasnoscia nasluchu, a pod
        `--wake` przeskakuje wpisy, ktorych agent nie zobaczyl. Klucz jest
        opcjonalny, wiec plik starszego klienta zostaje poprawny."""
        seq = self._state.get("wall_seen_seq")
        return seq if isinstance(seq, int) and not isinstance(seq, bool) else None

    def mark_wall(self, seq):
        """Zapamietaj, ze sciana do `seq` wlacznie jest za nami. Monotoniczne."""
        if isinstance(seq, bool) or not isinstance(seq, int) or seq < 0:
            raise SessionError(f"invalid seq: {seq!r}")
        with self._state_lock():
            disk, nasz = self._stan_locked()
            self._state = disk
            if seq > (-1 if self.wall_seen_seq is None else self.wall_seen_seq):
                disk["wall_seen_seq"] = seq
                self._zapisz_locked(disk, nasz)

    @property
    def codex_wake(self):
        """Stan `agentmachi codex-wake` (numery czekajace, wpis w kolejce).

        Siedzi w pliku sesji, bo ma dzielic los kursora: nowy hub na tym
        porcie albo `del` pokoju uniewazniaja oba naraz."""
        with self._state_lock():
            self._state, nasz = self._stan_locked()
        stan = self._state.get("codex_wake") if nasz else None
        return stan if isinstance(stan, dict) else {}

    def update_codex_wake(self, zmien):
        """`zmien(stan)` poprawia slownik w miejscu, pod JEDNYM lockiem
        z odczytem: nasluch dopisuje numer w innym watku niz ten,
        ktory zdejmuje wyslane, i osobny zapis zjadlby swieza wzmianke."""
        with self._state_lock():
            disk, nasz = self._stan_locked()
            stan = disk.get("codex_wake")
            stan = stan if isinstance(stan, dict) else {}
            zmien(stan)
            disk["codex_wake"] = stan
            self._zapisz_locked(disk, nasz)
        return stan

    def adopt_boot_identity(self, instance_id):
        """Przejmij tozsamosc, ktora POSZLA JUZ NA DRUT. Zwraca instance_id.

        Dotyczy wejscia BEZ nicka: nick nadaje hub, wiec plik sesji da
        sie zalozyc dopiero PO hello — a hello poszlo z tozsamoscia
        tymczasowa. Bez przejecia sesja dostaje swiezy losowy instance_id
        i rozjezdza sie z tym, co zna serwer. Skutek: pierwszy
        `agentmachi send --as <nick>` z tego samego komputera odbija sie od
        "nick zajety przez polaczonego <nick>" — serwer odmawia, gdy zywy
        nick nalezy do INNEGO instance_id. Czyli agent wchodzi, hub go
        nazywa, i on nie ma jak sie odezwac.

        Kursor leci do zera razem z tozsamoscia i to nie jest ostroznosc:
        hello poszlo z last_seq=0 sesji tymczasowej, wiec backlog przyszedl
        od poczatku. Nadany nick wraca do puli po poprzednim agencie, wiec
        pod ta sama nazwa moze lezec CUDZY kursor — a apply_frame tnie po
        `seq <= last_applied_seq` i zjadlby wlasnie dostarczona historie.
        """
        if not isinstance(instance_id, str) or not instance_id:
            raise SessionError(f"invalid instance_id: {instance_id!r}")
        with self._state_lock():
            disk, _ = self._stan_locked()
            disk["instance_id"] = instance_id
            disk["last_applied_seq"] = 0
            disk["applied_activations"] = []
            disk.pop("wall_seen_seq", None)
            disk.pop("codex_wake", None)
            self._zapisz_locked(disk, True)   # swiadoma zmiana
        return instance_id

    def is_activation_applied(self, activation_id):
        """Sam ODCZYT klucza idempotencji: True = juz zastosowana (suppress).
        NICZEGO nie zapisuje — mark_activation() wolaj DOPIERO PO udanym
        apply (crash miedzy apply a mark = retry ponowi apply, at-least-once;
        odwrotna kolejnosc gubi aktywacje bezpowrotnie)."""
        self._check_activation_id(activation_id)
        with self._state_lock():
            disk, nasz = self._stan_locked()
            self._state = disk
            return activation_id in disk["applied_activations"]

    def mark_activation(self, activation_id):
        """Zapisz aktywacje jako zastosowana (PO udanym apply); przycina
        okno do MAX_ACTIVATIONS. Idempotentne."""
        self._check_activation_id(activation_id)
        with self._state_lock():
            disk, nasz = self._stan_locked()
            if activation_id not in disk["applied_activations"]:
                disk["applied_activations"].append(activation_id)
                del disk["applied_activations"][:-MAX_ACTIVATIONS]
                self._zapisz_locked(disk, nasz)
            self._state = disk

    @staticmethod
    def _check_activation_id(activation_id):
        if not isinstance(activation_id, str) or not activation_id:
            raise SessionError(f"invalid activation_id: {activation_id!r}")

    def _reload_locked(self):
        # pod lockiem: swiezy odczyt z dysku (inny proces mogl zapisac)
        if not self.path.exists():
            return None
        return json.loads(self.path.read_text(encoding="utf-8"))

    def _stan_locked(self):
        """(stan, czy plik jest nadal nasz).

        `del` pokoju kasuje plik pod zywym klientem, a nowy zaklada juz ktos
        inny, z wlasnym `instance_id`. Nasz stan dotyczy wtedy starego logu:
        zyje dalej w pamieci i nie trafia na dysk, dopoki `przed_hello` nie
        wczyta wlasciwego przy powrocie na kanal."""
        disk = self._reload_locked()
        if disk is None or disk["instance_id"] != self.instance_id:
            return self._state, False
        return disk, True

    def _zapisz_locked(self, stan, nasz):
        if nasz:
            _atomic_write_0600(self.path, stan)
        self._state = stan


class _StateLock:
    """Krotki flock wokol read/modify/atomic-replace pliku sesji."""

    def __init__(self, lock_path):
        self._path = lock_path
        self._fd = None

    def __enter__(self):
        self._fd = _otworz_zamek(self._path, blocking=True)
        return self

    def __exit__(self, *exc):
        _unlock(self._fd)
        os.close(self._fd)
        self._fd = None
        return False
