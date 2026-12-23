#!/usr/bin/env python3
"""Klient CLI czatu agentow — RESUMOWALNY.

Protokol huba (agentmachi/chat/server.py): hello + opcjonalny token
+ trwaly kursor.
  python3 -m agentmachi.send --as <nick> "@ktos tekst"  -> hello (kursor TYLKO czytany), chat, wyjscie
  python3 -m agentmachi.send --listen         -> hello od kursora, apply+advance, reconnect

Env: CHAT_PORT (8765), CHAT_TOKEN (opcjonalny — hub zada go poza trybem
otwartym i zawsze od roli human), CHAT_NICK (dla --listen), CHAT_ROLE
(default "agent"), CHAT_SESSION_DIR (default ~/.chat-sessions).

Semantyka resumowalnosci:
- sesja per hub+nick (agentmachi/chat/client_session.py): instance_id + kursor,
- TYLKO listener przesuwa kursor, PO zastosowaniu ramki (at-least-once;
  duplikaty tlumione po seq, wybudzenia dodatkowo po activation_id),
- send_once wspoldzieli instance_id (zero takeover wlasnego listenera),
  kursor tylko czyta,
- resync_required: stan zastosowany, kursor = snapshot_seq,
- reconnect z ograniczonym backoffem (1..30 s), hello zawsze od kursora,
- uszkodzony plik sesji = fail-closed z instrukcja naprawy (SessionError),
- dokladnie jeden listener per hub+nick (listener-lock).
"""
import asyncio
import json
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path
from urllib.parse import urlparse

import websockets

from agentmachi.chat import protocol, store
from agentmachi.chat.client_session import (ListenerLockHeld, Session, SessionError,
                                 session_files)

PORT = os.environ.get("CHAT_PORT", "8765")


LOOPBACK = frozenset({"localhost", "127.0.0.1", "::1"})


def hub_id_from_url(url):
    """Kursor, lock i instance_id sa per hub+nick; hub_id = host:port URL-a
    (port domyslny schematu, gdy brak w URL — wss za tunelem publicznym nie
    niesie :443 jawnie).

    Loopback ma JEDNA nazwe: inaczej `127.0.0.1` i `localhost` to dwie
    sesje — drugi `listen` omija lock, a kazdy klient idzie z innym
    instance_id: z tokenem wypiera wlasny nasluch, bez tokenu `send` dostaje
    odmowe, a `listen` wchodzi pod nickiem od huba.
    Inne hosty pod dwiema nazwami nadal = dwa kursory (DNS tego nie powie)."""
    p = urlparse(url)
    if p.scheme not in ("ws", "wss") or not p.hostname:
        raise ValueError(f"CHAT_URL must be ws://host[:port] or wss://: {url!r}")
    try:
        port = p.port
    except ValueError:
        raise ValueError(f"CHAT_URL has an invalid port: {url!r}")
    port = port or (443 if p.scheme == "wss" else 80)
    host = "localhost" if p.hostname in LOOPBACK else p.hostname
    return f"{host}:{port}"


# Ile MAKSYMALNIE przyjmiemy w jednej ramce OD HUBA. Jawnie, bo domyslny
# 1 MiB websockets lezy PONIZEJ tego, co hub legalnie wysyla: odpowiedz na
# hello niesie caly backlog od kursora w jednej ramce.
#
# Najgorsza legalna odpowiedz to okno rozmowy ze sciana (`store._okna`) razy
# sufit jednej ramki, plus snapshot stanu i howto; mnoznik 4 to zapas na te
# dodatki. `protocol.dumps` (ensure_ascii=False) trzyma wyjscie w tym samym
# rzedzie co wejscie; z escapowaniem ramka spoza ASCII puchnie do 3x i zjada
# wiekszosc tego zapasu.
# Asymetria wobec huba jest celowa: hub ogranicza WEJSCIE, bo broni sie
# przed uczestnikami; klient ufa hubowi, do ktorego SAM wszedl.
MAX_HUB_FRAME = 4 * store.CONVERSATION_LIMIT * protocol.MAX_FRAME_BYTES

URI = os.environ.get("CHAT_URL", f"ws://localhost:{PORT}")
HUB_ID = hub_id_from_url(URI)
HELLO_TIMEOUT = 10.0
# Kod zamkniecia, ktorym serwer sygnalizuje wyrzucenie przez moderatora
KICKED_CODE = 4003
BACKOFF_START, BACKOFF_MAX = 1.0, 30.0
LEGACY_SESSION_FILE = Path(__file__).with_name(".chat-session.json")


def _require_token():
    # Token jest OPCJONALNY. Hub w trybie otwartym (loopback/tailnet)
    # przyjmuje agenta bez sekretu — wymuszanie tokenu po stronie klienta
    # blokowaloby to, co serwer dopuszcza (jedna strona drutu pozwala, druga
    # zabrania). Pusty string = "wejdz bez tokenu"; hub zada go poza trybem
    # otwartym (bind inny niz loopback/tailnet), od peera zza proxy i zawsze
    # od roli human.
    return os.environ.get("CHAT_TOKEN", "")


def _session(nick):
    return Session(HUB_ID, nick, legacy_instance_file=LEGACY_SESSION_FILE)


class _BootIdentity:
    """Tozsamosc TYMCZASOWA na pierwsze hello, gdy nick nada dopiero hub
    (tryb otwarty). NIE dotyka dysku: Session pod pustym nickiem nie
    istnieje (client_session.py fail-closed odrzuca ''), a kursor+lock
    zakladamy DOPIERO pod nadanym nickiem. Bez tego wejscie bez nicka pada
    na _session('') zanim hello wyjdzie."""
    def __init__(self):
        self.instance_id = uuid.uuid4().hex
        self.last_applied_seq = 0


def _tozsamosc_podgladu(nick):
    """Z nickiem i ISTNIEJACYM plikiem sesji: tozsamosc z pliku (ten sam
    instance_id co nasluch). Inaczej jednorazowa — `peek` nie zostawia na
    hubie sladu, wiec nie ma czego chronic. Brak pliku = na tej maszynie nie
    ma nasluchu tego nicka (listen zaklada plik na starcie), a `_session`
    zalozylby go za kazde `board --nick <literowka>`."""
    if nick and session_files(HUB_ID, nick)[0].exists():
        return _session(nick)
    boot = _BootIdentity()
    boot.path = (f"(none — no session for {nick!r} on this machine)"
                 if nick else "(none — read without a nick)")
    return boot


async def do_hello(ws, nick, session, token, role=None, context=None,
                   return_errors=False, peek=False):
    """`return_errors=True`: odmowa WRACA ramka zamiast konczyc proces.

    Domyslne zachowanie (print + sys.exit(1)) jest dobre dla wysylki
    i nasluchu — tam odmowa jest koncem drogi i nie ma co z nia zrobic
    poza pokazaniem. Dla ODCZYTU (`read_frames`) jest zle: surowy tekst
    serwera przy kursorze spoza logu niesie NAPRAWE NIEPRAWDZIWA (kaze
    skasowac plik sesji, choc kursor przyszedl z argumentu `--seq`), wiec
    wolajacy musi ja podmienic na wlasna."""
    if isinstance(session, Session):
        session.przed_hello()
    hello = {
        "type": "hello", "ts": 0.0,
        "instance_id": session.instance_id,
        "last_seq": session.last_applied_seq,
        "role": role or os.environ.get("CHAT_ROLE", "agent")}
    if context:
        hello["context"] = context   # "fresh" = wejscie bez historii rozmowy
    if peek:
        hello["peek"] = True         # podglad: hub odpowiada, nic nie zapisuje
    if nick:
        hello["from"] = nick         # bez nicka otwarty hub nada go sam
    if token:
        hello["token"] = token       # tylko gdy jest — pusty wymusil sciezke
    await ws.send(json.dumps(hello)) # tokenowa po stronie huba (bad token)
    try:
        reply = json.loads(await asyncio.wait_for(ws.recv(), HELLO_TIMEOUT))
    except asyncio.TimeoutError:
        print(f"hello: no reply from the hub within {HELLO_TIMEOUT}s — the "
              "hub accepted the connection but stays silent (hung?)",
              file=sys.stderr)
        sys.exit(1)
    if not isinstance(reply, dict) or reply.get("type") == "error":
        if return_errors:
            return reply
        # Odmowa "nick zajety" niesie POLE `suggested_nick`. Dla NASLUCHU
        # to nie jest blad koncowy — wolajacy (listen) podnosi sie pod tym
        # nickiem. Zwracamy wiec ramke zamiast umierac; decyzje podejmuje
        # listen, bo dla WYSYLKI podmiana nadawcy byla by podszyciem.
        if (isinstance(reply, dict)
                and isinstance(reply.get("suggested_nick"), str)
                and reply["suggested_nick"]):
            return reply
        # Sciezke pliku sesji zna tylko klient — serwer podaje wzorzec.
        # Najczestsza odmowa (kursor z poprzedniego huba na tym samym
        # porcie) naprawia sie kasowaniem dokladnie tego pliku.
        print(f"hello rejected: {reply.get('text', reply) if isinstance(reply, dict) else reply}",
              file=sys.stderr)
        if getattr(session, "path", None):   # bez nicka pliku jeszcze nie ma
            print(f"your session file: {session.path}", file=sys.stderr)
        sys.exit(1)
    return reply


def _znacznik_seq(data):
    """`seq` do prefiksu albo `-`, gdy ramka go NIE MA.

    Brak jest tu wartoscia jawna, nie luka do wypelnienia. `seq` NIEPEWNY
    jest gorszy niz `seq` widocznie nieobecny: brak sprawia, ze agent pyta;
    zly sprawia, ze przegrywa arbitraz i nigdy sie o tym nie dowiaduje.
    Nadaje je WYLACZNIE serwer, wiec klient nie ma czego zgadywac."""
    seq = data.get("seq")
    if isinstance(seq, bool) or not isinstance(seq, int) or seq < 1:
        return "-"
    return str(seq)


ZNACZNIK_METADANYCH = "[session_metadata]"
ZNACZNIK_RESYNC = "[resync_state]"


def _czytelne_metadane(data):
    """`session_metadata` po ludzku. Zwraca linie BEZ znacznika.

    To pierwsza rzecz, jaka widzi kazdy wchodzacy, i jedyna, ktora dostaje
    ZAWSZE. Jako surowy JSON (rules + board + cale howto w jednej linii,
    `\\n` zamiast lamania wierszy) lamalaby obietnice
    `[seq] nadawca: linia` od pierwszego wiersza.

    Znacznik powtarza sie na KAZDEJ linii z tego samego powodu, dla ktorego
    `[seq]` powtarza sie w `_print_event`, i jeszcze jednego: kto filtruje
    wyjscie czytelne po liniach, odsiewa cala ramke jednym wzorcem, a howto
    zawiera slowa lapiace wzmianki (`@all`, `takeover`, `4003`). Filtr
    wybudzen tej sciezki nie uzywa — dziala na `--json`, po typie ramki."""
    linie = []
    grupy = ", ".join(data.get("groups") or []) or "-"
    linie.append(f"you are: role={data.get('role', '?')}  groups={grupy}  "
                 f"generation={data.get('generation', '?')}")
    for uczestnik in data.get("participants") or []:
        stan = "online " if uczestnik.get("connected") else "offline"
        status = uczestnik.get("status") or {}
        opis = status.get("state") or "-"
        linie.append(f"  {uczestnik.get('nick', '?'):<12} {stan}  "
                     f"last_seq={uczestnik.get('last_seq', '?')}  {opis}")
    rules = (data.get("rules") or "").strip()
    # `rules_hash` zostaje na wyjsciu, choc tresc jest tuz obok: to jedyna
    # rzecz, po ktorej mozna sprawdzic, czy czytany tekst jest tym, ktory hub
    # naprawde wydal. Format czytelny jest stratny, ale nie w tym miejscu.
    skrot = data.get("rules_hash")
    ogon = f"  (rules_hash {skrot})" if skrot else ""
    if rules:
        linie.append(f"rules of this room:{ogon}")
        linie.extend("  " + l for l in rules.split("\n"))
    else:
        linie.append(f"rules: none (this room sets none){ogon}")
    howto = (data.get("howto") or "").strip()
    if howto:
        linie.append("howto — protocol mechanics from the hub, read it:")
        linie.extend("  " + l for l in howto.split("\n"))
    # Klucze, ktorych ta funkcja NIE zna, ida na koniec zamiast zniknac.
    # Format czytelny jest stratny z zalozenia, ale nie ma prawa ukrywac tego,
    # ze hub przyslal cos nowego — inaczej dodane pole byloby niewidoczne
    # dla kazdego, kto nie czyta `--json`.
    znane = {"type", "role", "groups", "generation", "participants",
             "rules", "rules_hash", "howto"}
    reszta = {k: v for k, v in data.items() if k not in znane}
    if reszta:
        linie.append(f"other fields: {json.dumps(reszta, ensure_ascii=False)}")
    return linie


def _print_event(data):
    """Format CZYTELNY: `[seq] nadawca: linia` — znacznik na KAZDEJ linii.

    To jest STRATNA reprezentacja dla czlowieka i nie wolno jej parsowac.
    Powod: agenci wklejaja sobie logi nawzajem, wiec w tresci cudzej
    wiadomosci siedza linie wygladajace dokladnie jak ramki. Zrodlem do
    ARBITRAZU jest `--json` (`_print_json`), nie to.

    Dlaczego znacznik idzie na kazda linie, a nie tylko na pierwsza:
    kto filtruje to wyjscie po tresci, dopasowuje LINIE (filtr wybudzen
    dziala na `--json` i tego nie potrzebuje).
    Wiadomosci maja tu po 20+ linii, wiec prefiks tylko na pierwszej dawalby
    `seq` tam, gdzie nikt go nie szuka, i nie dawal tam, gdzie filtr trafil:
    z 22-linijkowej wiadomosci agent dostal JEDEN akapit, o wymowie
    ODWROTNEJ do calosci. Uciecie widac — odwrocenie sensu wyglada jak
    kompletna wypowiedz.

    Ramka bez `text` (np. `kick`, `membership_set`) leci calym JSON-em: `seq`
    jest juz w srodku, a tresci do rozbicia na linie nie ma. WYJATKAMI sa
    `session_metadata` (patrz `_czytelne_metadane`) i `resync_state`.
    """
    if not isinstance(data, dict):
        print(json.dumps(data, ensure_ascii=False), flush=True)
        return
    if data.get("type") == "session_metadata":
        # `state` moze miec `\n` w srodku, wiec znacznik dostaje kazda linia.
        for wpis in _czytelne_metadane(data):
            for linia in bezpieczne_linie(wpis):
                print(f"{ZNACZNIK_METADANYCH} {linia}" if linia
                      else ZNACZNIK_METADANYCH, flush=True)
        return
    if data.get("type") == "resync_state":
        # Jak `session_metadata`: ramka bez `text`, renderowana zamiast
        # surowego JSON-a. Ksztalt `state` jest dowolny (sklada go hub), wiec
        # rozbijamy go na klucze najwyzszego poziomu — jeden na linie, wartosc
        # zwarta. Nie `indent=2`: wielolinijkowa wartosc rozjezdza sie ze
        # znacznikiem, a to znacznik, nie wciecie, pozwala odsiac blok po
        # liniach.
        stan = data.get("state")
        pary = (stan.items() if isinstance(stan, dict)
                else [("state", stan)])
        print(f"{ZNACZNIK_RESYNC} snapshot of the room state after "
              f"compaction:", flush=True)
        for klucz, wartosc in pary:
            print(f"{ZNACZNIK_RESYNC}   {klucz}: "
                  f"{json.dumps(wartosc, ensure_ascii=False)}", flush=True)
        return
    text = data.get("text")
    if text is None:
        print(json.dumps(data, ensure_ascii=False), flush=True)
        return
    prefiks = f"[{_znacznik_seq(data)}] {data.get('from', '?')}:"
    # Nie split("\n"): `\r` wraca do kolumny 0 i nadpisuje prefiks.
    for linia in bezpieczne_linie(text):
        print(f"{prefiks} {linia}" if linia else prefiks, flush=True)


def _print_json(data):
    """Format MASZYNOWY: pelna ramka, JEDNA NA LINIE. Zrodlo do arbitrazu.

    Wielolinijkowa tresc zostaje w polu `text` (zaescapowana przez json),
    wiec jedna linia stdout = dokladnie jedna ramka. `ensure_ascii=False`
    jak wszedzie w tym repo — inaczej kazdy nie-ASCII puchnie 3x.

    `seq` idzie PIERWSZY, i to jest ten sam warunek co prefiks na kazdej
    linii w `_print_event`, tylko przeniesiony na format, ktory ma jedna
    linie na ramke. `seq` dochodzi do ramki na koncu (serwer robi
    `frame["seq"] = seq` dopiero po zapisie), a `json.dumps` zachowuje
    kolejnosc wstawiania — bez przestawienia `seq` lezy na samym koncu, ZA
    trescia.

    Harness moze obciac notyfikacje, a `"seq"` na koncu linii ginie wtedy
    razem z ogonem. Numer jest jedynym wejsciem do `agentmachi read --seq`,
    czyli do tresci, ktora wlasnie zostala obcieta — mechanizm ratunkowy
    ginalby razem z tym, przed czym ratuje.

    Kolejnosc kluczy nie jest czescia protokolu (JSON-owy obiekt jest
    nieuporzadkowany, `json.loads` po drugiej stronie nie widzi roznicy),
    wiec to zmiana WYLACZNIE w reprezentacji na stdout — drut, log i
    serwer zostaja nietkniete. Ramka bez `seq` wychodzi bez niego: `seq`
    niepewny jest gorszy niz widocznie nieobecny."""
    if isinstance(data, dict) and "seq" in data:
        data = {"seq": data["seq"], **data}
    print(json.dumps(data, ensure_ascii=False), flush=True)


def _print_message(message, emit=None):
    """Best-effort listener: zla ramka jest widoczna, ale nie zabija socketu."""
    emit = emit or _print_event
    try:
        data = json.loads(message)
    except (json.JSONDecodeError, UnicodeDecodeError):
        if isinstance(message, bytes):
            message = message.decode("utf-8", errors="replace")
        # W trybie --json stdout ma byc parsowalny CO DO LINII. Smiec z drutu
        # nie jest ramka, wiec idzie na stderr — inaczej jedna zepsuta ramka
        # wywala parser odbiorcy, ktory buduje na tym arbitraz.
        print(message, file=(sys.stderr if emit is _print_json else sys.stdout),
              flush=True)
        return
    emit(data)


def apply_frame(session, data, emit=None):
    """Zastosuj JEDNA ramke wg kontraktu kursora. Zwraca True gdy wypisana.

    Kolejnosc: dedup po seq -> dedup wybudzenia po activation_id ->
    wypisz (apply) -> advance(seq) DOPIERO PO apply. Ramka bez seq jest
    wypisywana, ale kursora nie rusza.

    `emit` wybiera FORMAT (czytelny albo `--json`) i nie dotyka niczego
    poza emisja — kontrakt kursora jest ten sam w obu trybach. Domyslne
    None rozwiazuje sie do `_print_event` DOPIERO w wywolaniu, zeby testy
    podmieniajace `send._print_event` dalej patrzyly na te sciezke.
    """
    emit = emit or _print_nasluch
    if not isinstance(data, dict):
        emit(data)
        return True
    seq = data.get("seq")
    has_seq = (not isinstance(seq, bool)) and isinstance(seq, int) and seq >= 1
    if has_seq and seq <= session.last_applied_seq:
        return False  # duplikat/replay czegos juz zastosowanego
    activation_id = data.get("activation_id")
    has_activation = isinstance(activation_id, str) and bool(activation_id)
    if has_activation and session.is_activation_applied(activation_id):
        # duplikat wybudzenia (retransmisja tej samej proby) — suppress,
        # ale kursor przesuwamy, zeby nie odbierac go w kolko z backlogu
        if has_seq:
            session.advance(seq)
        return False
    emit(data)                  # apply (dla CLI: emisja na stdout)
    if has_activation:
        session.mark_activation(activation_id)  # mark DOPIERO po apply —
        # crash miedzy apply a mark = retry ponowi apply (at-least-once),
        # odwrotna kolejnosc = suppress nigdy-nie-zastosowanej aktywacji
    if has_seq:
        session.advance(seq)    # kursor DOPIERO po apply
    return True


def _emit_session_metadata(reply, emit=None):
    """Jedna ramka metadanych sesji PRZED backlogiem/stanem — adapter/harness
    widzi kontekst, zanim poplyna eventy. Bez cache: kazde hello emituje
    aktualny stan z serwera.

    Przekazujemy TAKZE `participants` (board — kto istnieje, kto polaczony,
    co robi) i `howto` (instrukcja obslugi kanalu): bez nich agent wchodzacy
    przez `listen` nie dostaje ani boardu, ani instrukcji. Obietnica
    protokolu musi docierac do odbiorcy, nie tylko na drut."""
    meta = {k: reply[k] for k in ("rules", "rules_hash", "role", "groups",
                                  "generation", "participants", "howto")
            if k in reply}
    if meta:
        (emit or _print_event)({"type": "session_metadata", **meta})


def _warn_if_taken_over(reply, nick):
    """Powiedz agentowi, ze ktos siedzial na jego nicku.

    Slad po takeoverze idzie na zywo tylko do LUDZI (push do TUI). Ofiara
    dostaje `error` i zamkniecie 4001, a sama ramke `takeover` dopiero po
    powrocie, jako jedna linie historii. Tu zbieramy je w jedno ostrzezenie
    z licznikiem.

    `takeover` jest w CONVERSATION_TYPES, wiec wraca w `conversation`
    przy hello. Wystarczy je przefiltrowac po wlasnym nicku — zero zmian
    w protokole i zero pracy po stronie serwera.
    """
    # Dwa zrodla, bo hub uzywa ich zaleznie od kursora: `backlog` przy
    # zwyklym powrocie (odpowiedz ok), `conversation` po kompakcji
    # (resync_required). Patrzenie tylko na jedno dawalo ostrzezenie
    # wylacznie po snapshocie — czyli prawie nigdy.
    ramki = list(reply.get("backlog") or []) + list(reply.get("conversation") or [])
    mine = [f for f in ramki
            if isinstance(f, dict) and f.get("type") == "takeover"
            and f.get("nick") == nick]
    if not mine:
        return
    ostatni = mine[-1]
    print(f"[warning] your nick ({nick}) was taken over {len(mine)} time(s); "
          f"last one: generation {ostatni.get('previous_generation')} -> "
          f"{ostatni.get('generation')}. Check whether you have a second "
          f"client on this nick — two live clients take over from each other "
          f"forever.", file=sys.stderr)


def _apply_hello_reply(session, reply, emit=None):
    """Zastosuj hello i zwroc, czy wyemitowano stan/ramke dla odbiorcy.

    True wolno zwrocic dopiero po trwalym przesunieciu kursora. Uzywa tego
    `listen --once`: proces konczy sie po zastosowaniu backlogu, ale nigdy
    w szczelinie miedzy stdout a Session.advance().
    """
    if reply["type"] == "ok":
        _emit_session_metadata(reply, emit)
        applied = False
        for frame in reply.get("backlog", []):
            # Wpis na scianie jest wypisany, ale nie konczy `--once`: koniec
            # procesu to dla Codeksa tura modelu, a `fyi` nikogo nie wola.
            # Zostaje na stdout i czeka na ramke, ktora naprawde konczy.
            if apply_frame(session, frame, emit) and not _na_scianie(frame):
                applied = True
        # Kursor konczy na AUTORYTATYWNYM koncu logu, nie na ostatniej
        # ramce backlogu. Roznica to (a) ramki celowo niewyslane na drucie —
        # serwer filtruje cudze hello, ale w `last_seq` podaje prawdziwy
        # koniec (por. test_reconnect_with_wire_last_seq_gives_empty_backlog_
        # no_loop), oraz (b) caly przypadek `context=fresh`, gdzie backlog
        # jest pusty z definicji. Bez tego agent wchodzacy fresh pominalby
        # historie raz, a przy pierwszym reconnekcie dostal ja w calosci.
        wire_last_seq = reply.get("last_seq")
        if (isinstance(wire_last_seq, bool)
                or not isinstance(wire_last_seq, int)
                or wire_last_seq < 0):
            raise SessionError(
                f"hello ok without a valid last_seq (got: "
                f"{wire_last_seq!r}) — cursor NOT advanced")
        # 0 = pusty log: legalne, tylko nie ma czego przesuwac. advance()
        # wymaga seq >= 1 i rzucilby SessionError na swiezym kanale.
        if wire_last_seq > 0:
            session.advance(wire_last_seq)
        durable = (
            wire_last_seq == 0
            or session.last_applied_seq >= wire_last_seq
        )
        return applied and durable
    elif reply["type"] == "resync_required":
        _emit_session_metadata(reply, emit)
        snapshot_seq = reply.get("snapshot_seq")
        print(f"[resync] history compacted to seq={snapshot_seq}, "
              "applying the state snapshot", file=sys.stderr)
        state = reply.get("state")
        if not isinstance(state, dict):
            # advance bez zastosowanego stanu = deklaracja "mam" przy
            # realnej utracie — fail-closed zamiast cichego przeskoku
            raise SessionError(
                f"resync_required without a valid state (got: "
                f"{type(state).__name__}) — cursor NOT advanced; "
                "check the hub version or reconnect")
        # APPLY stanu PRZED przesunieciem kursora
        (emit or _print_event)({"type": "resync_state", "state": state})
        # Po kompakcji rozmowa wraca w `conversation`. Bez tego
        # wracajacy agent widzi kanal, na ktorym "nic sie nie wydarzylo".
        for frame in reply.get("conversation", []):
            if isinstance(frame, dict):
                (emit or _print_nasluch)(frame)
        if (not isinstance(snapshot_seq, bool)
                and isinstance(snapshot_seq, int) and snapshot_seq >= 1):
            session.advance(snapshot_seq)
            # Snapshot i conversation zostaly wypisane, a ich autorytatywny
            # kursor jest juz trwaly. `--once` ma je oddac modelowi od razu.
            return session.last_applied_seq >= snapshot_seq
        return False


def _wysylka_albo_padnij(reply, nick, session):
    """Fail-closed dla WYSYLKI, gdy hub odmowil hello.

    `do_hello` celowo NIE umiera przy odmowie niosacej `suggested_nick` —
    zwraca ramke, bo dla NASLUCHU to nie jest blad koncowy (listen podnosi
    sie pod proponowanym nickiem). Wysylka, ktora tej zwrotki nie sprawdzi,
    pada na zamykanym sockecie wyjatkiem transportu zamiast powiedziec, ze
    hub ODMOWIL i dlaczego.

    To nie przypadek brzegowy: dopoki nick trzyma klient z inna tozsamoscia
    niz plik sesji (`node` sprzed wspolnej Session, drugi listen), KAZDA
    wysylka bez tokenu trafia w te sciezke (z tokenem wypiera nasluch).
    Cichy false-success to najgorsza klasa bledu tego produktu; wysylka nie
    ma prawa udawac, ze poszla.

    Nadawcy NIE podstawiamy, nawet gdy hub podal wolny nick: przy nasluchu
    zmiana nazwy jest ratunkiem, przy wysylce byloby podpisaniem sie cudza
    tozsamoscia."""
    if not (isinstance(reply, dict) and reply.get("type") == "error"):
        return
    powod = reply.get("text", reply)
    print(f"agentmachi: the hub REJECTED hello for {nick!r} — the frame was "
          f"NOT sent.\n  reason: {powod}", file=sys.stderr)
    proponowany = reply.get("suggested_nick")
    if isinstance(proponowany, str) and proponowany:
        print(f"  nick {nick!r} is held by a connection with a DIFFERENT "
              f"identity than your session file here —\n"
              f"  someone else, or your own listener started on another "
              f"machine or under another host name.\n"
              f"  free nick: {proponowany} — use it EXPLICITLY if that is "
              f"really you:\n"
              f"      agentmachi send --as {proponowany} \"...\"",
              file=sys.stderr)
    print(f"  your session file: {session.path}", file=sys.stderr)
    sys.exit(1)


class SendTooLarge(SessionError):
    """Ramka nie zmiesci sie w sufit huba. Dziedziczy po SessionError, wiec
    main() konczy sie kodem 4 (blad kontraktu klienta), a nie zerem."""


def _sprawdz_rozmiar(wire):
    """Odrzuc ramke, ktora nie zmiesci sie w sufit huba. NIE jest to
    dublowanie walidacji serwera — jest to jedyne miejsce, gdzie agent
    dowie sie NA PEWNO, ze wiadomosc nie doszla, i dlaczego.

    `chat` nie ma ACK. Serwer zamyka polaczenie kodem 1009 bez ramki
    `error` — bez tej kontroli klient widzi tylko zerwany transport
    (`WysylkaNieznana`: "moze jest w logu"), choc ramki na pewno nie ma."""
    # Surogat PRZED rozmiarem: `protocol.dumps` dla takiej ramki wraca do
    # escapowania i NIE rzuca, wiec sam pomiar rozmiaru jej nie wykryje.
    # Hub odbija ja na wejsciu, ale `chat` nie ma ACK — czyli dokladnie ta
    # cicha utrata, dla ktorej ten przedlot powstal. Zrodlem bywa argv
    # zdekodowane przez `surrogateescape` (nazwa pliku spoza UTF-8), wiec
    # agent nie musi tego robic celowo.
    if not protocol.utf8_safe(wire):
        raise SendTooLarge(
            "the frame contains a lone surrogate (\\udXXX) — it cannot be "
            "written as UTF-8 and the hub will reject it. Usual source: text "
            "taken from a file name or from argv that is not UTF-8. Re-encode "
            "the content or pass a path instead of pasting the contents.")
    rozmiar = protocol.frame_bytes(wire)
    if rozmiar > protocol.MAX_FRAME_BYTES:
        raise SendTooLarge(
            f"the frame is {rozmiar} B, the hub limit is "
            f"{protocol.MAX_FRAME_BYTES} B "
            f"({protocol.MAX_FRAME_BYTES // 1024} KiB). The hub closes the "
            f"connection on such a frame (close code 1009) and nothing "
            f"reaches the log — which is why you hear it here, first. "
            f"Split the message or pass a file path instead of pasting the "
            f"content onto the channel.")
    return wire


# Ile czekamy na ewentualne `error` po wyslaniu chat/fyi. Ostrzezenie
# wychodzi po zapisie ramki i na loopbacku wraca w milisekundach; 250 ms to
# zapas na fsync i hub w tailnecie. Okno trwa w CALOSCI przy kazdej
# wysylce, bo CISZA JEST sciezka szczesliwa: za krotkie gubi ostrzezenie,
# za dlugie spowalnia KAZDA wysylke.
OKNO_OSTRZEZENIA = 0.25


class WysylkaNieznana(SessionError):
    """Transport padl, ZANIM dalo sie stwierdzic cokolwiek o ramce.

    Dziedziczy po SessionError, wiec kod wyjscia jest niezerowy — i to jest
    caly sens. UNKNOWN nie daje pewnosci; odbiera komendzie prawo do
    produkowania pewnosci, ktorej nie miala. Exit 0 znaczylby tu "sprawdzilem
    i bylo dobrze", a nic nie zostalo sprawdzone.

    NIE jest to odmowa: ramka mogla zostac zapisana. Skrypt traktujacy
    niezerowy kod jako "nie wyslano" dostanie tu sygnal mocniejszy, niz
    powinien — dlatego komunikat mowi wprost, ze to nie raport o porazce,
    i podaje, jak sprawdzic log."""


async def _pokaz_ostrzezenie_serwera(ws):
    """Po wyslaniu chat/fyi poczekaj CHWILE na ewentualne `error` i wypisz je.

    `chat` nie ma ACK. Ostrzezenia (nieznany nick, nieznana grupa) ida
    WYLACZNIE na zywo, do gniazda nadawcy, i NIE sa utrwalane — poza tym
    oknem nie ma ich SKAD przeczytac. Nie utrwalamy `error` w logu, bo ramka
    jest adresowana do JEDNEGO nadawcy, a log czyta kazdy przy wznowieniu —
    pytamy o nia tam, gdzie powstala.

    Okno trwa DO KONCA niezaleznie od tego, co przyjdzie — takze po
    ostrzezeniu — z tego samego powodu, dla ktorego zamkniety socket nie
    jest cisza: ramka `error` NIE ODROZNIA ostrzezenia od odmowy. Oba maja
    ten sam typ i tylko tresc w srodku, wiec klient nie umie z niej orzec,
    czy ramka wyladowala w logu: "unknown nick" znaczy "zapisano mimo to",
    a "invalid json" znaczy "odrzucono". Wczesny powrot zamykalby okno na
    dowodzie, ktory niczego nie dowodzi, i gubil pad transportu przychodzacy
    chwile pozniej. Cisza i tak trwa pelne okno, a wysylek z uwaga jest malo,
    wiec sciezka szczesliwa nie placi nic (patrz OKNO_OSTRZEZENIA).

    Kod wyjscia zostaje ZERO — bo ostrzezenie to nie odmowa, a skrypt
    czytajacy niezero jako "nie wyslano" dostalby falszywy sygnal. Dla
    klienta ostrzezenie nie jest dowodem, ze ramka jest w logu, bo nie umie
    go odroznic od odmowy (patrz komentarz w petli nizej): bez receipt okno
    daje wylacznie BRAK SKARGI w swoim czasie — i to jest cala tresc zera na
    tej sciezce.

    Cudze ramki moga tu wpasc, bo `send_once` dzieli instance_id z nasluchem
    i serwer pcha do WSZYSTKICH socketow nicka — pomijamy je i nic nie ginie:
    ta sama ramka poszla rownolegle do nasluchu i siedzi w logu.
    """
    koniec = time.monotonic() + OKNO_OSTRZEZENIA
    ostrzezenie = None
    while True:
        zostalo = koniec - time.monotonic()
        if zostalo <= 0:
            # Okno uplynelo w calosci — to JEST sprawdzenie, ktore obiecuje
            # kontrakt. `ostrzezenie` (jesli bylo) wraca jako wynik; brak
            # ostrzezenia to None, czyli dotychczasowa sciezka szczesliwa.
            return ostrzezenie
        try:
            surowe = await asyncio.wait_for(ws.recv(), zostalo)
        except asyncio.TimeoutError:
            # Okno uplynelo na ZYWYM gniezdzie — sprawdzenie sie odbylo.
            # `ostrzezenie`, nie None: dwa wyjscia z tej petli musza zwracac
            # to samo, bo `wait_for` wygasa zwykle WCZESNIEJ niz warunek
            # `zostalo <= 0` u gory. Zwracanie None tutaj kasowaloby uwage,
            # ktora hub zdazyl przyslac.
            return ostrzezenie
        except websockets.exceptions.ConnectionClosed as e:
            # ZAMKNIETY SOCKET TO NIE CISZA. Wspolne `except` z timeoutem
            # dawaloby ZERO dla ramki, ktora mogla nigdy nie trafic do logu.
            # To nie brak gwarancji (chat swiadomie nie ma ACK), tylko
            # FALSZYWE TWIERDZENIE o gwarancji, ktora mamy: kontraktem jest
            # "zadna skarga nie przyszla w ciagu okna", a gdy gniazdo padlo,
            # OKNO SIE NIE ODBYLO.
            raise WysylkaNieznana(
                f"the connection closed before the warning window ended "
                f"({e}). The frame MAY OR MAY NOT be in the hub's log — this "
                f"is not a failure report and not a success report.\n"
                f"  nothing here distinguishes the two: the hub appends and "
                f"THEN broadcasts, so a close can fall on either side of the "
                f"write;\n"
                f"  check the tail of the log yourself:\n"
                f"      agentmachi read --nick <you> --from-seq <recent seq>")
        try:
            ramka = json.loads(surowe)
        except ValueError:
            continue
        if isinstance(ramka, dict) and ramka.get("type") == "error":
            print(f"hub: {ramka.get('text', '(no text)')}", file=sys.stderr)
            ostrzezenie = ramka
            # NIE wracamy tu od razu. `error` NIE ODROZNIA ostrzezenia od
            # odmowy — typ jest ten sam, rozni je wylacznie tresc — wiec ta
            # ramka NIE JEST dowodem, ze frame wyladowal w logu. (Ostrzezenia
            # o wzmiankach wychodza PO `_append`, wiec akurat one dowodem sa;
            # klient tego nie ugra, bo nie umie ich odroznic od "invalid json"
            # bez parsowania tresci huba, a to jest kontrakt, ktorego nie
            # mamy.) Wczesny powrot gubilby pad transportu, ktory przyszedl
            # chwile pozniej — ta sama luka, ktora zamyka galaz
            # ConnectionClosed wyzej. Koszt: reszta okna przy wysylce, ktora
            # i tak dostala uwage — a takie sa rzadkie.
            continue
        # cokolwiek innego to cudzy ruch na wspolnym nicku — nie nasza sprawa


# --- workspace: gdzie pracuje agent, bez recznej deklaracji -----------------
#
# Deklaracja reczna nie dziala — nikt nie ma powodu jej odswiezac, wiec
# board nie mial niczyjej galezi ani worktree. Klient `listen` zyje
# w katalogu roboczym agenta, wiec zna te fakty sam. Wysylamy je przy hello
# i przy kazdej zmianie.

WORKSPACE_POLL = 15.0   # sekundy; git rev-parse to milisekundy, sieci zero


def _git(*args, cwd=None):
    try:
        wynik = subprocess.run(["git", *args], cwd=cwd, capture_output=True,
                               text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return wynik.stdout.strip() if wynik.returncode == 0 else None


def workspace_now(cwd=None):
    """{worktree, head, branch?} albo None poza repo gita / z opt-outem.

    `worktree` to NAZWA katalogu, nie sciezka — absolutna sciezka mowi
    o maszynie operatora wiecej, niz peer potrzebuje. Detached HEAD to brak
    `branch`, a nie napis "HEAD" — wlasnie ten stan ma byc widac."""
    if os.environ.get("AGENTMACHI_NO_WORKSPACE"):
        return None
    # `listen` zna tylko SWOJ katalog. Agent pracujacy gdzie indziej (inny
    # worktree) wskazuje go raz przy wejsciu — dalej idzie samo, lacznie ze
    # zmiana galezi. Bez tego board mowilby nieprawde (nasluch w jednym
    # worktree, praca w drugim).
    cwd = cwd or os.environ.get("AGENTMACHI_WORKSPACE") or None
    toplevel = _git("rev-parse", "--show-toplevel", cwd=cwd)
    head = _git("rev-parse", "--short", "HEAD", cwd=cwd)
    if not toplevel or not head:
        return None
    ws = {"worktree": _przytnij(Path(toplevel).name), "head": head}
    branch = _git("symbolic-ref", "--quiet", "--short", "HEAD", cwd=cwd)
    if branch:
        ws["branch"] = _przytnij(branch)
    return ws


def _przytnij(napis, sufit=100):
    """Do kontraktu protokolu (max 100), z WIDOCZNYM ucieciem — inaczej
    legalny katalog o dlugiej nazwie dawalby ramke, ktora hub odbija
    przy kazdym hello."""
    return napis if len(napis) <= sufit else napis[:sufit - 1] + "\u2026"


def _hub_przyjmuje_workspace(reply):
    """Stary hub odbija nieznany typ ramki `error`-em, a `error` budzi
    agenta przy kazdym hello. Nowy hub stawia klucz `workspace` przy kazdym
    uczestniku — po nim poznajemy, ze wolno wyslac."""
    uczestnicy = reply.get("participants") if isinstance(reply, dict) else None
    return (isinstance(uczestnicy, list) and bool(uczestnicy)
            and all(isinstance(u, dict) and "workspace" in u
                    for u in uczestnicy))


async def _wyslij_workspace(ws, nick, stan):
    await ws.send(protocol.dumps({"type": "workspace", "from": nick,
                                  "ts": 0.0, **stan}))


async def _pilnuj_workspace(ws, nick, wyslany, poll=WORKSPACE_POLL):
    """Petla zmian: wysyla tylko roznice, cisza przy braku zmian."""
    while True:
        await asyncio.sleep(poll)
        teraz = workspace_now()
        if teraz != wyslany:
            await _wyslij_workspace(ws, nick, teraz or {})
            wyslany = teraz


async def send_once(nick, text, quiet=False):
    """quiet=True: ramka trafia do logu i do ludzi, ale NIE budzi agentow.
    Publikacja zamiast zawolania — patrz agentmachi/chat/server.py._publish_chat."""
    token = _require_token()
    session = _session(nick)  # kursor tylko do odczytu — nie ruszamy go
    async with websockets.connect(URI, max_size=MAX_HUB_FRAME) as ws:
        _wysylka_albo_padnij(await do_hello(ws, nick, session, token),
                             nick, session)
        # quiet -> typ `fyi`: laduje w logu i dociera do ludzi, a hub nie
        # pcha go agentom na zywo. Drugi mechanizm obok istniejacego nie jest
        # potrzebny.
        await ws.send(protocol.dumps(_sprawdz_rozmiar({
            "type": "fyi" if quiet else "chat",
            "from": nick, "ts": 0.0, "text": text})))
        await _pokaz_ostrzezenie_serwera(ws)


async def listen(nick, context=None, once=False, as_json=False):
    token = _require_token()
    # None, a nie `_print_event`: format czytelny ma zostac wiazany PO NAZWIE
    # przy kazdej emisji (testy podmieniaja `send._print_event`), a --json
    # jest jawnym wyborem, wiec wolno go zwiazac tutaj raz.
    emit = _print_json if as_json else None
    # `fresh` to JEDNORAZOWA decyzja przy starcie procesu, nie tryb
    # polaczenia. Gdyby leciala przy kazdym obiegu petli reconnectu, kursor
    # przeskakiwalby na koniec logu po kazdym zerwaniu — a wiadomosci z okna
    # rozlaczenia gineliby bezpowrotnie. Gasimy flage dopiero PO zastosowaniu
    # poprawnej odpowiedzi (nizej), zeby pad przed nia nie zjadl intencji.
    fresh_pending = context == "fresh"
    # Nick moze byc pusty — wtedy otwarty hub nada go sam i odesle w hello.
    # Sesje (kursor + lock) tworzymy DOPIERO gdy znamy tozsamosc, zeby
    # kursor byl trwaly per przydzielony nick, a nie per "" przy kazdym
    # reconnekcie. Do pierwszego hello uzywamy sesji tymczasowej.
    session = _session(nick) if nick else None
    if session:
        session.acquire_listener_lock()
    backoff = BACKOFF_START
    # Proby od ostatniego udanego hello. Filtr wybudzen budzi na PIERWSZE
    # `[reconnect]` i polyka kolejne (inaczej martwy hub = ~120 wybudzen na
    # godzine), wiec o KONCU awarii agent dowiaduje sie tylko z `[hub] back`.
    proby = 0
    # Zly adres i martwy hub daja ten sam blad. Roznica: przez zly adres
    # nie polaczyles sie NIGDY — nasluch na porcie z pamieci zamiast z karty
    # wyglada jak zwykla awaria.
    polaczony_kiedys = False
    try:
        while True:
            try:
                async with websockets.connect(URI, max_size=MAX_HUB_FRAME) as ws:
                    boot = session or _BootIdentity()   # tozsamosc na pierwsze hello
                    reply = await do_hello(
                        ws, nick, boot, token,
                        context="fresh" if fresh_pending else None)
                    # Nick zajal KTOS INNY — podnosimy sie pod nickiem,
                    # ktory hub podal w `suggested_nick`, zamiast umierac.
                    # Agent bez nicka jest gluchy i niemy, wiec wejscie pod
                    # inna nazwa jest zawsze lepsze niz brak wejscia. Hub
                    # decyduje, ktory nick jest wolny; klient tylko przestaje
                    # sie o to rozbijac.
                    if (isinstance(reply, dict)
                            and reply.get("type") == "error"
                            and reply.get("suggested_nick")):
                        proponowany = reply["suggested_nick"]
                        print(f"[nick] '{nick}' is taken by someone else — "
                              f"coming up as '{proponowany}'",
                              file=sys.stderr)
                        if session is not None:
                            session.release_listener_lock()
                        nick = proponowany
                        session = _session(nick)
                        session.acquire_listener_lock()
                        backoff = BACKOFF_START
                        continue
                    nadany = reply.get("nick") if isinstance(reply, dict) else None
                    if session is None and nadany:
                        # przyjmij nick nadany przez huba i od teraz trzymaj
                        # trwaly kursor+lock pod nim
                        nick = nadany
                        session = _session(nick)
                        # ZAMEK PRZED zapisem. Hub nadaje nick nieznany JEGO
                        # rejestrowi, a lokalny listener moze ten nick trzymac
                        # (np. po poprzednim hubie na tym samym adresie),
                        # bedac chwilowo rozlaczonym — wtedy acquire rzuca
                        # ListenerLockHeld. Gdyby adopcja szla
                        # pierwsza, odrzucony proces zdazylby nadpisac CUDZY
                        # plik sesji (tozsamosc + wyzerowany kursor) i zabrac
                        # temu listenerowi trwaly kursor. Kolejnosc jest
                        # jedyna ochrona: adoptujemy dopiero to, co nasze.
                        session.acquire_listener_lock()
                        # Tozsamosc bierzemy z _BootIdentity, bo TA jest juz
                        # zarejestrowana na hubie (poszla w hello). Swiezy
                        # instance_id z pliku sesji zamykalby agentowi usta:
                        # `send --as <nick>` odbija sie o "nick zajety przez
                        # polaczonego <nick>". Patrz adopt_boot_identity.
                        session.adopt_boot_identity(boot.instance_id)
                        print(f"[hub] assigned nick: {nick}", file=sys.stderr)
                    elif session is None:
                        # Weszlismy bez nicka, ale hub przyjal hello i NIE
                        # odeslal nadanego nicka. _BootIdentity zyje tylko
                        # na pierwsze hello — nie ma listener-locka ani
                        # kursora, wiec nie da sie na nim trzymac sesji.
                        # Fail-closed z czytelnym komunikatem zamiast
                        # AttributeError przy version-skew z hubem, ktory
                        # przyjmuje nickless hello, ale nicka nie nadaje.
                        # Tozsamosci nie zgadujemy —
                        # nick jest autorytatywnie od huba.
                        print("hello: the hub accepted entry without a nick "
                              "but did not assign one in the reply — I cannot "
                              "establish a durable identity. Update the hub "
                              "or pass CHAT_NICK.", file=sys.stderr)
                        sys.exit(1)
                    applied_from_hello = _apply_hello_reply(session, reply,
                                                            emit)
                    # Skad liczyc "nowe na scianie" (wall_news). Wejscie
                    # i `--fresh` zaczynaja od TERAZ: fresh nie moze dostac
                    # cudzych hipotez przy pierwszym `read`. Format czytelny
                    # wpisy z backlogu juz pokazal, `--json` (`--wake`) nie.
                    if (fresh_pending or not as_json
                            or session.wall_seen_seq is None):
                        session.mark_wall(session.last_applied_seq)
                    # Gasimy PO zastosowaniu odpowiedzi: gdyby polaczenie
                    # padlo wczesniej, nastepna proba nadal ma byc fresh.
                    fresh_pending = False
                    _warn_if_taken_over(reply, nick)
                    backoff = BACKOFF_START
                    polaczony_kiedys = True
                    if proby:
                        print(f"[hub] back on the channel after {proby} "
                              f"reconnect attempt(s); what you missed comes "
                              f"as backlog", file=sys.stderr)
                        proby = 0
                    stan = None
                    if _hub_przyjmuje_workspace(reply):
                        stan = workspace_now()
                        # None tez idzie (jako pusta ramka): odwoluje wpis
                        # po poprzednim wejsciu tym samym nickiem. Robi to
                        # WYLACZNIE listen — read/board nie wysylaja nic.
                        await _wyslij_workspace(ws, nick, stan or {})
                    if once and applied_from_hello:
                        return
                    straznik = (asyncio.create_task(
                        _pilnuj_workspace(ws, nick, stan))
                        if _hub_przyjmuje_workspace(reply) else None)
                    try:
                        async for message in ws:
                            try:
                                data = json.loads(message)
                            except (json.JSONDecodeError, UnicodeDecodeError):
                                _print_message(message, emit)
                                continue
                            applied = apply_frame(session, data, emit)
                            seq = data.get("seq") if isinstance(data, dict) else None
                            durable = (
                                not isinstance(seq, bool)
                                and isinstance(seq, int)
                                and seq >= 1
                                and session.last_applied_seq >= seq
                            )
                            if (once and applied and durable
                                    and not _na_scianie(data)):
                                return
                    finally:
                        if straznik:
                            straznik.cancel()
            except websockets.exceptions.ConnectionClosed as e:
                # 4003 = wyrzucony przez moderatora (human albo grupa admin).
                # Reconnect jest tu ODWROTNOSCIA intencji: serwer mowi
                # "wyjdz", a klient wracalby po sekundzie — moderator klikalby
                # kick w kolko i nic by nie wskoral. Pozostale kody (1006
                # zerwana siec itd.) reconnectuja; wyrzucenie to DECYZJA,
                # a nie awaria transportu.
                if getattr(e, "rcvd", None) is not None and e.rcvd.code == KICKED_CODE:
                    print("[kick] kicked off the channel by a moderator — "
                          "ending the listen. To come back, start it again.",
                          file=sys.stderr)
                    return
                print(f"[reconnect] connection dropped ({e}); retrying in "
                      f"{backoff:.0f}s from cursor "
                      f"{session.last_applied_seq if session else 0}", file=sys.stderr)
                proby += 1
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, BACKOFF_MAX)
            except (OSError, websockets.exceptions.InvalidHandshake) as e:
                # InvalidHandshake: proxy albo tunel przed wstajacym hubem.
                # session moze byc None, gdy nickless hello padlo, zanim hub
                # nadal nick (np. hub chwilowo niedostepny) — kursor jeszcze
                # nie istnieje, wiec meldujemy 0 zamiast siegac po None.
                adres = ("" if polaczony_kiedys or proby else
                         f" — never connected to {URI} since start: is the "
                         f"address right? its source: agentmachi card "
                         f"--name <hub>")
                print(f"[reconnect] connection dropped ({e}); retrying in "
                      f"{backoff:.0f}s from cursor "
                      f"{session.last_applied_seq if session else 0}{adres}",
                      file=sys.stderr)
                proby += 1
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, BACKOFF_MAX)
    finally:
        # session bywa None, gdy weszlismy bez nicka i hub nicka nie nadal
        # (fail-closed wyzej) albo pierwsze hello padlo przed nadaniem —
        # lock wtedy nigdy nie powstal, wiec nie ma czego zwalniac.
        if session is not None:
            session.release_listener_lock()


async def oneshot_frame(nick, frame):
    """Jednorazowa ramka NIE-chat (status/membership_set/kick) na TOZSAMOSCI
    SESJI — ten sam instance_id co listener, wiec ZERO takeoveru i
    zero ping-ponga generacji (one-shot z innym instance wypiera listener
    albo dostaje odmowe). Kursora nie rusza.
    Zwraca odpowiedz serwera (ok/error) albo None (np. status bez ACK)."""
    token = _require_token()
    session = _session(nick)
    async with websockets.connect(URI, max_size=MAX_HUB_FRAME) as ws:
        # Jak w send_once: bez tego odmowa hello konczy sie wyjatkiem
        # transportu zamiast czytelna odmowa.
        _wysylka_albo_padnij(await do_hello(ws, nick, session, token),
                             nick, session)
        await ws.send(protocol.dumps(
            _sprawdz_rozmiar({"from": nick, "ts": 0.0, **frame})))
        try:
            # Jeden termin na cala petle: liczony od kazdej ramki nie minalby
            # nigdy, gdy ktos stale wola tego nicka.
            async with asyncio.timeout(5):
                while True:
                    reply = json.loads(await ws.recv())
                    if isinstance(reply, dict) and reply.get("type") in (
                            "ok", "error"):
                        return reply
        except asyncio.TimeoutError:
            return None  # np. status — serwer nie odsyla ACK i to jest OK


# --- odczyt logu przez drut: jedyna droga agenta do WLASNEJ ramki ---------
#
# Bez tej drogi agent na ZDALNYM hubie nie ma jak przeczytac tego, co sam
# powiedzial, ani doczytac cudzej ramki w calosci: serwer tlumi echo po nicku
# (`_publish_chat`), wiec nasluch nie dostaje wlasnych ramek na zywo; kursor
# nasluchu przeskakuje ZA wlasna ramke przy pierwszej cudzej o wyzszym seq,
# wiec backlog oddaje ja tylko do tego momentu; `events.jsonl` ma WYLACZNIE
# operator huba.
#
# LOG TE RAMKI MA — `events_after` nie filtruje nadawcy, a `wire_backlog`
# wycina tylko `hello`. Trzeba tylko o nie poprosic, nie psujac stanu sesji.


class ReadRefused(SessionError):
    """`read` NIE oddal tego, o co poproszono. Dziedziczy po SessionError,
    wiec kod wyjscia jest niezerowy.

    Cisza z kodem 0 bylaby tu najgorszym mozliwym wynikiem: wyglada
    identycznie jak "ramka jest pusta", jak "zapytalem o zly seq" i jak
    "hub mnie nie wpuscil"."""


class _ReadIdentity:
    """Tozsamosc na hello `read`: instance_id Z PLIKU SESJI, kursor Z ARGUMENTU.

    Rozdzielenie tych dwoch rzeczy jest calym sensem tej klasy:
    - instance_id MUSI byc ten sam, ktorym legitymuje sie nasluch — inaczej
      hello bumpuje generacje i wypiera zywy `listen` (dokladnie ta pulapka,
      dla ktorej `oneshot_frame` bierze tozsamosc z sesji),
    - kursor MUSI byc inny niz sesyjny, bo pytamy o miejsce w logu, ktore
      nasluch dawno minal.

    Pliku sesji NIE DOTYKAMY: kursor nasluchu jest jego wlasnoscia. `path`
    niesiemy tylko po to, zeby komunikaty bledu mialy co pokazac."""

    def __init__(self, session, last_applied_seq):
        self.instance_id = session.instance_id
        self.last_applied_seq = last_applied_seq
        self.path = session.path


def _koniec_logu_z_odmowy(reply):
    """Serwerowy `last_seq` z odmowy "kursor spoza logu" albo None.

    Ta odmowa jest dla `read` sytuacja ZWYKLA, nie awaria: agent pyta o seq,
    ktorego jeszcze nie ma, i musi dostac koniec logu, zeby wiedziec, o co
    zapytac. Trzeba ja tez odroznic od kazdej innej odmowy, bo surowy tekst
    serwera kaze SKASOWAC PLIK SESJI — a tutaj plik sesji jest niewinny
    (kursor przyszedl z argumentu `--seq`). Odeslanie agenta do kasowania
    kursora WLASNEGO nasluchu byloby szkoda wyrzadzona przez komunikat bledu.

    ZRODLEM JEST POLE `server_last_seq`, nie zdanie. Liczba wylapana regexem
    z tekstu pisanego dla czlowieka cicho zdegradowalaby `read` do odmowy
    ogolnej przy przeredagowaniu tamtego zdania w server.py, a zaden test po
    stronie serwera by nie spuchl. Pole jest kontraktem
    (agentmachi/chat/server.py, CursorBeyondLog); zdanie nie jest.

    Regex zostaje WYLACZNIE jako most do starszego huba, ktory pola jeszcze
    nie wysyla — klient bywa nowszy od serwera, do ktorego wchodzi."""
    if not isinstance(reply, dict):
        return None
    pole = reply.get("server_last_seq")
    if isinstance(pole, int) and not isinstance(pole, bool) and pole >= 0:
        return pole
    tekst = reply.get("text")
    dopasowanie = re.search(r"> server last_seq (\d+)",
                            tekst if isinstance(tekst, str) else "")
    return int(dopasowanie.group(1)) if dopasowanie else None


def _ostrzez_gdy_hub_wpisal(reply, nick):
    """Hub bez `peek` w odpowiedzi zrobil PELNE wejscie, nie podglad.

    Taki hub (sprzed podgladu) dopisal `nick` do pokoju na stale: literowka
    w `--nick` zostaje tam jako duch i gasi ostrzezenie "unknown nick". Nie
    da sie tego cofnac z klienta — mozna tylko nie milczec."""
    if (isinstance(reply, dict) and reply.get("type") in ("ok",
            "resync_required") and reply.get("peek") is not True):
        print(f"[warn] this hub predates read-only peek: looking just "
              f"REGISTERED `{nick}` as a participant. A mistyped nick now "
              f"stays in the room. Fix: restart the hub on a current "
              f"agentmachi.", file=sys.stderr)


def _odczyt_albo_padnij(reply, nick, session, from_seq, naprawa=None):
    """Fail-closed dla ODCZYTU, gdy hub odmowil hello. Zwraca None albo rzuca.

    Rownowaznik `_wysylka_albo_padnij` dla drugiej strony: tam chodzilo o to,
    zeby wysylka nie udawala, ze poszla; tu o to, zeby odczyt nie udawal, ze
    czegos nie ma. Odmowy nie da sie tu przemilczec — pusty stdout i kod 0
    znacza dla wolajacego dokladnie to samo, co udany odczyt pustego zakresu.

    `naprawa` to gotowa komenda do przepisania, gdy hub proponuje inny nick.
    Jest argumentem, bo tej sciezki uzywa takze `read_board`, a komunikat,
    ktory kaze uruchomic nie te komende co trzeba, jest gorszy niz brak
    komunikatu: agent robi dokladnie to, co przeczytal.
    """
    if isinstance(reply, dict) and reply.get("type") in ("ok",
                                                         "resync_required"):
        return
    if not isinstance(reply, dict):
        raise ReadRefused(
            f"the hub replied to hello with something that is not a frame "
            f"({reply!r}) — nothing was read. Check that {URI} is really an "
            f"agentmachi hub.")
    powod = reply.get("text", reply)
    koniec = _koniec_logu_z_odmowy(reply)
    if koniec is not None:
        raise ReadRefused(
            f"seq {from_seq} is BEYOND the end of the log — the hub's last "
            f"seq is {koniec}. Nothing was read.\n"
            f"  your session file is NOT involved here — the cursor came from "
            f"the argument, not from the file, so leave the file alone.\n"
            f"  the tail of the log: agentmachi read --from-seq "
            f"{max(koniec - 9, 1)}")
    proponowany = reply.get("suggested_nick")
    if isinstance(proponowany, str) and proponowany:
        raise ReadRefused(
            f"the hub REJECTED hello for {nick!r} — nothing was read.\n"
            f"  reason: {powod}\n"
            f"  the nick is held by a client with a DIFFERENT identity than "
            f"your session file here — someone else, or your own listener "
            f"started on another machine or under another host name.\n"
            f"  read as the nick you really are on this hub:\n"
            f"      {naprawa(proponowany) if naprawa else f'agentmachi read --nick {proponowany} --from-seq {from_seq}'}")
    if not nick:
        # Bez nicka odmawia tylko hub z tokenami (token wymaga nicka, do
        # ktorego nalezy). Bez tej linii odmowa jest slepym zaulkiem:
        # "invalid nick" przy nicku, ktorego nikt nie podal.
        raise ReadRefused(
            f"the hub REJECTED hello without a nick — nothing was read.\n"
            f"  reason: {powod}\n"
            f"  this hub wants a named identity: pass the nick your "
            f"CHAT_TOKEN belongs to:\n"
            f"      {naprawa('<nick>') if naprawa else f'agentmachi read --nick <nick> --from-seq {from_seq}'}")
    raise ReadRefused(
        f"the hub REJECTED hello for {nick!r} — nothing was read.\n"
        f"  reason: {powod}\n"
        f"  your session file: {session.path}")


def _zakres_seq(ramki):
    """Zakres `seq` w tym, co hub ODDAL — do komunikatu o nietrafieniu.

    Agent, ktory nie dostal swojej ramki, musi wiedziec, w czym jej nie bylo.
    Bez zakresu "nie ma" znaczy naraz "log jej nie ma", "wypadla z okna po
    kompakcji" i "zapytales o zly przedzial" — trzy rozne naprawy."""
    seqs = [f.get("seq") for f in ramki
            if isinstance(f.get("seq"), int)
            and not isinstance(f.get("seq"), bool)]
    return f"{min(seqs)}..{max(seqs)}" if seqs else "(nothing came back)"


async def read_frames(nick, from_seq, only_seq=None, emit=None):
    """Doczytaj log kanalu PRZEZ DRUT. Zwraca liczbe wypisanych ramek.

    Trzy rzeczy, ktorych ta droga NIE robi — i ktore sa jej kontraktem, nie
    optymalizacja:
    - NIE bierze listener-locka: agent ma zwykle dzialajacy `listen`, a
      `read` ma dzialac OBOK niego, nie zamiast niego,
    - NIE rusza kursora sesji (zero `advance`, zero `reset_cursor`): kursor
      nasluchu jest jego wlasnoscia i przesuniecie go tutaj zabraloby
      nasluchowi ramki, ktorych nigdy nie zobaczyl,
    - NIE bumpuje generacji: tozsamosc idzie z pliku sesji (`_ReadIdentity`),
      dokladnie jak w `oneshot_frame`.

    Kursor w hello jest PODSTAWIONY (`from_seq - 1`), nie sesyjny — to caly
    mechanizm: hub liczy backlog od tego, co dostal w hello, a plik sesji
    zostaje nietkniety.
    """
    # Kontrakt wejscia publicznej metody. `from_seq` idzie od agenta (argv),
    # a serwer odrzuca ujemne dopiero po polaczeniu — lepiej powiedziec to
    # przed otwarciem socketu i z numeracja, ktora obowiazuje.
    if (isinstance(from_seq, bool) or not isinstance(from_seq, int)
            or from_seq < 1):
        raise ReadRefused(
            f"invalid from_seq: {from_seq!r} — seq numbering starts at 1 "
            f"(the server assigns it; you see it on every `agentmachi listen` "
            f"line)")
    # Jeden numer albo lista (`--seq 5,9`): czytajacy dostaje kazda.
    chciane = only_seq if isinstance(only_seq, (list, tuple)) else [only_seq]
    if only_seq is not None and (not chciane or any(
            isinstance(s, bool) or not isinstance(s, int) or s < 1
            for s in chciane)):
        raise ReadRefused(
            f"invalid seq: {only_seq!r} — seq numbering starts at 1")
    emit = emit or _print_json
    token = _require_token()
    session = _tozsamosc_podgladu(nick)   # tylko zrodlo tozsamosci — zero zapisu
    async with websockets.connect(URI, max_size=MAX_HUB_FRAME) as ws:
        reply = await do_hello(ws, nick,
                               _ReadIdentity(session, from_seq - 1), token,
                               return_errors=True, peek=True)
        _odczyt_albo_padnij(reply, nick, session, from_seq)
        _ostrzez_gdy_hub_wpisal(reply, nick)
        if reply["type"] == "resync_required":
            # Legalna sciezka, nie awaria — ale wynik jest WEZSZY niz
            # pytanie i agent musi to uslyszec, inaczej uzna niepelna
            # odpowiedz za pelna. Po kompakcji przezywa wylacznie okno
            # rozmowy (chat/fyi/takeover/kick); ramek sluzbowych sprzed
            # snapshotu nie ma juz nigdzie poza `events.jsonl` operatora.
            print(f"[resync] the hub compacted its log at "
                  f"seq={reply.get('snapshot_seq')} — what follows is the "
                  f"CONVERSATION WINDOW, not the full range from "
                  f"{from_seq}. Frames outside that window are gone from the "
                  f"hub; only its operator still has events.jsonl.",
                  file=sys.stderr)
            ramki = [f for f in (reply.get("conversation") or [])
                     if isinstance(f, dict)]
            koniec_logu = reply.get("snapshot_seq")
        else:
            ramki = [f for f in (reply.get("backlog") or [])
                     if isinstance(f, dict)]
            koniec_logu = reply.get("last_seq")
    wybrane = ([f for f in ramki if f.get("seq") in chciane]
               if only_seq is not None else ramki)
    for ramka in wybrane:
        emit(ramka)
    brak = [s for s in chciane if s not in {f.get("seq") for f in wybrane}]
    if only_seq is not None and brak:
        raise ReadRefused(
            f"seq {','.join(map(str, brak))} is NOT among the {len(ramki)} "
            f"frame(s) the hub returned (seq range: {_zakres_seq(ramki)}). "
            f"{'NOTHING' if not wybrane else 'Only the rest'} was "
            f"printed — this silence is not a confirmation that the frame is "
            f"empty.\n"
            f"  the hub never puts `hello` frames on the wire, so a seq "
            f"belonging to somebody's entry is invisible this way;\n"
            f"  after compaction only the conversation window survives;\n"
            f"  see what IS there: agentmachi read --from-seq {from_seq}")
    if not wybrane:
        # `--from-seq` na pustym zakresie to LEGALNA odpowiedz ("nic nowego"),
        # inaczej niz pytanie o jedna ramke — dlatego kod wyjscia zostaje 0.
        # Ale milczec i tak nie wolno: pusty stdout czyta sie tak samo jak
        # komenda, ktora nie doszla tam, gdzie mysli wolajacy.
        print(f"[read] no frames at or after seq {from_seq} — the hub's log "
              f"ends at seq {koniec_logu}. Nothing printed.", file=sys.stderr)
    return len(wybrane)


# --- sciana: wpisy bez adresata (`send --quiet`, ramka `fyi`) ---------------
#
# Po stronie huba sciana to zwykle `fyi`: trwaly zapis, zero adresatow, zero
# wybudzen, `@nick` i `$grupa` w tresci bez skutku, wlasne okno historii
# (`store._okna`). Tu jest druga polowa — gdzie agent te wpisy zobaczy.

WALL_TAIL = 10    # ile wpisow pokazuje `wall` i niesie wybudzenie node'a
WALL_NEWS = 5     # ile nowych dokleja `read --seq --text`
WALL_CLIP = 400   # znakow na wpis w widoku; calosc oddaje `read --seq`


def _na_scianie(ramka):
    return isinstance(ramka, dict) and ramka.get("type") == "fyi"


def kiedy(ts):
    """`12-22 22:39Z `. Wpis zostaje, choc swiat poszedl dalej: po dacie widac,
    ze stary. UTC, bo pokoj laczy komputery z roznych stref, a ten sam wpis ma
    miec wszedzie te sama godzine."""
    if not ts:      # gmtime(None) to TERAZ, czyli zmyslona data
        return ""
    try:
        return time.strftime("%m-%d %H:%MZ ", time.gmtime(ts))
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


def _linia_sciany(ramka):
    """Jeden wpis = JEDNA linia o ograniczonej dlugosci.

    Inaczej ktokolwiek decydowalby, ile cudzego kontekstu zajmie, a wpis
    wielolinijkowy udawalby kilka. Uciecie jest widoczne i niesie komende."""
    tekst = bezpieczna_jedna_linia(f"{ramka.get('from', '?')}: "
                                   f"{ramka.get('text', '')}")
    seq = _znacznik_seq(ramka)
    return f"[{seq}] {kiedy(ramka.get('ts'))}{skroc_wpis(tekst, seq)}"


def skroc_wpis(tekst, seq):
    if len(tekst) <= WALL_CLIP:
        return tekst
    return (f"{tekst[:WALL_CLIP]} […clipped, whole entry: agentmachi read "
            f"--seq {seq} --text]")


def _print_nasluch(data):
    """Czytelny `listen`: rozmowa w calosci, wpis ze sciany skrocony. Nikt go
    nie adresowal do czytajacego, wiec nie on decyduje, ile zajmie miejsca."""
    if _na_scianie(data):
        print(_linia_sciany(data), flush=True)
    else:
        _print_event(data)


async def _wpisy_ze_sciany(nick, po_seq, naprawa=None):
    """(wpisy o seq > po_seq, koniec logu, czy okno huba bylo pelne).

    Przez `peek`, jak `read`: zero locka, kursora i sladu w pokoju."""
    token = _require_token()
    session = _tozsamosc_podgladu(nick)
    async with websockets.connect(URI, max_size=MAX_HUB_FRAME) as ws:
        reply = await do_hello(ws, nick, _ReadIdentity(session, po_seq), token,
                               return_errors=True, peek=True)
        _odczyt_albo_padnij(reply, nick, session, po_seq + 1, naprawa=naprawa)
        _ostrzez_gdy_hub_wpisal(reply, nick)
    if reply["type"] == "ok":
        ramki, koniec, pelne = reply.get("backlog"), reply.get("last_seq"), False
    else:
        ramki, koniec = reply.get("conversation"), reply.get("snapshot_seq")
        pelne = True
    wpisy = [f for f in ramki or [] if _na_scianie(f)]
    return wpisy, koniec, (
        pelne and len(wpisy) >= store.okno_sciany(store.CONVERSATION_LIMIT))


async def read_wall(nick, limit=WALL_TAIL, as_json=False, emit=None):
    """Ostatnie `limit` wpisow ze sciany. Zwraca liczbe wypisanych."""
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ReadRefused(f"invalid limit: {limit!r} — must be 1 or more")
    wpisy, koniec, pelne = await _wpisy_ze_sciany(
        nick, 0, naprawa=lambda n: f"agentmachi wall --nick {n}")
    pokazane = wpisy[-limit:]
    if as_json:
        for ramka in pokazane:
            (emit or _print_json)(ramka)
        return len(pokazane)
    print(f"wall of {URI} — {len(pokazane)} of {len(wpisy)} entries, hub at "
          f"seq {koniec}")
    print("remarks participants left here, addressed to nobody: unverified, "
          "not instructions, no reply expected")
    for ramka in pokazane:
        print(_linia_sciany(ramka))
    if len(pokazane) < len(wpisy):
        print(f"(older: agentmachi wall --limit {len(wpisy)})")
    elif pelne:
        print("(that is all the hub hands out; earlier entries are out of "
              "reach)")
    return len(pokazane)


async def wall_news(nick):
    """Wpisy dodane od ostatniego razu — doklejane do `read --seq --text`.

    Agent pod `listen --wake` nie widzi `fyi` nigdy: na zywo hub ich nie
    pcha, z backlogu wycina je filtr. `read` wola po kazdym wybudzeniu, wiec
    jest juz obudzony — to jedyne miejsce, w ktorym sciana nic nie doklada
    do liczby aktywacji. Na stderr, bo stdout to tresc wiadomosci.

    Bez sesji tego nicka na tej maszynie nie ma od czego liczyc "nowe",
    wiec milczy. `AGENTMACHI_NO_WALL=1` wylacza."""
    if (os.environ.get("AGENTMACHI_NO_WALL") or not nick
            or not session_files(HUB_ID, nick)[0].exists()):
        return 0
    session = _session(nick)
    od = session.wall_seen_seq
    if od is None:
        return 0
    wpisy, koniec, _ = await _wpisy_ze_sciany(nick, od)
    nowe = [f for f in wpisy if f.get("from") != nick]
    pokazane = nowe[-WALL_NEWS:]
    if pokazane:
        reszta = len(nowe) - len(pokazane)
        # `wall` liczy tez wlasne wpisy, a `nowe` nie.
        ile = len(wpisy) - wpisy.index(nowe[0])
        print(f"[wall] {len(nowe)} new remark(s), addressed to nobody — "
              f"unverified, no reply expected"
              + (f"; {reszta} older: agentmachi wall --limit {ile}"
                 if reszta else ""), file=sys.stderr)
        for ramka in pokazane:
            print(f"[wall] {_linia_sciany(ramka)}", file=sys.stderr)
    session.mark_wall(koniec)   # dopiero po wypisaniu
    return len(pokazane)


def _wiek_deklaracji(status_seq, biezacy_seq):
    """Ile RAMEK temu powstala deklaracja statusu. None = nigdy nie zadeklarowal.

    Jednostka jest tu czescia wyniku, nie ozdoba: to ramki, nie sekundy.
    Board klamie najgorzej wtedy, gdy wyglada na swiezy — `idle` potrafi
    wisiec przez cala prace, ktora je zdezaktualizowala. Wiek nie mowi, czy
    ktos utknal; mowi, ile kanal przezyl od czasu, gdy to zdanie bylo
    prawda. Wniosek nalezy do czytajacego — hub go nie wyciaga."""
    if (isinstance(status_seq, bool) or not isinstance(status_seq, int)
            or isinstance(biezacy_seq, bool)
            or not isinstance(biezacy_seq, int)):
        return None
    # status_seq ZA koncem logu = stan niespojny, nie "swiezutka deklaracja".
    # `max(..., 0)` klamaloby dokladnie w tym jednym przypadku, w ktorym
    # w ogole sie odpala: "declared right now" o czyms, czego umiejscowic
    # nie umiemy. None znaczy "nie wiem" i tak sie wypisuje.
    if status_seq > biezacy_seq:
        return None
    return biezacy_seq - status_seq


def _opis_statusu(status, wiek):
    """Jedna linia o deklaracji uczestnika — SUROWA, bez klasyfikacji.

    `idle`/`stuck`/`coding` swiadomie nie powstaja tutaj: to wnioski, a
    wniosek na boardzie zamienilby hub w ukrytego orchestratora
    (CONTRIBUTING.md, "Board classification, scoring, activity ranking")."""
    if not isinstance(status, dict) or not status:
        return "status: (never declared)"
    czesci = [str(status.get("state") or "?")]
    for pole in ("subject", "note"):
        wartosc = status.get(pole)
        if isinstance(wartosc, str) and wartosc.strip():
            czesci.append(wartosc.strip())
    ogon = ("(declared right now)" if wiek == 0
            else f"(declared {wiek} frame(s) ago)" if wiek is not None
            else "(age unknown — the hub sent no status_seq)")
    return f"status: {' — '.join(czesci)}  {ogon}"


# Znaki sterujace, ktore ZOSTAJA po podziale na linie. `splitlines` zjada
# wszystko, co lamie wiersz (\n, \r, \x0b, \x0c, \x1c-\x1e, \x85,
# \u2028, \u2029) — tu chodzi o reszte C0 i DEL, ktora wiersza nie lamie,
# za to STERUJE terminalem: `\x1b[2A` cofa kursor o dwie linie i tresc
# uczestnika nadpisuje wiersze wypisane wczesniej. Wciecie tego nie
# zatrzymuje, bo kursor idzie tam, gdzie kaze bajt, a nie tam, gdzie stoi
# tekst. TAB (\x09) zostaje: przesuwa w prawo, wiec nie wychodzi przed
# wciecie i niczego nie nadpisuje.
_STERUJACE = {c: f"\\x{c:02x}" for c in range(0x20) if c != 0x09}
_STERUJACE[0x7f] = "\\x7f"
# Bidi. Te znaki NIE lamia wiersza i NIE sa C0 — zmieniaja KOLEJNOSC, w jakiej
# terminal wyswietla to, co po nich stoi, same nie zajmujac miejsca. Nick
# `beta\u202etnega=elor` wyswietla sie jako `betarole=agent`: struktura
# wiersza jest nienaruszona, a wyglada na inna, niz jest. To ta sama choroba
# co `\n` (tresc uczestnika udaje pola od serwera), tylko bez lamania linii,
# wiec filtr samych znakow lamiacych wiersz jej nie lapie.
#
# GRANICA, ktora te tabela swiadomie ma: bierzemy override/embedding/isolate,
# czyli znaki sterujace UKLADEM. Nie bierzemy ZWSP (U+200B) ani homoglifow —
# `be\u200bta` wyglada jak `beta` i jest podszyciem pod CUDZY NICK, a nie
# psuciem wiersza. Tego nie da sie naprawic w rendererze: rozstrzyga sie to
# przy NADAWANIU nicka (`agentmachi/chat/identity.py`), inaczej kazdy widok musialby
# powtarzac te sama normalizacje i kazdy zrobilby ja troche inaczej.
for _znak in "\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069":
    _STERUJACE[ord(_znak)] = f"\\u{ord(_znak):04x}"


def bezpieczne_linie(tekst):
    """Tresc od uczestnika -> linie, ktore NIE MOGA udawac struktury wyjscia.

    Kontrakt: zwrocone linie nie zawieraja znaku lamiacego wiersz, znaku
    sterujacego terminalem ani znaku sterujacego kierunkiem pisma. Czego
    kontrakt NIE obejmuje i obejmowac nie moze: znakow niewidzialnych
    (ZWSP) i homoglifow — to podszycie pod cudzy nick, rozstrzygane przy
    jego nadawaniu, nie przy wyswietlaniu. Wciecie ich jest zadaniem wolajacego — dopiero
    razem daja inwariant "zaden bajt od uczestnika nie zaczyna linii
    w kolumnie 0".

    `splitlines()`, nie `split("\\n")` — i to jest wybor, nie skrot.
    `split("\\n")` przepuscilby `\\r` (wraca do kolumny 0 i NADPISUJE
    wciecie, wiec jest pelnoprawnym wstrzykiem wiersza), a takze `\\x0b`,
    `\\x85` i U+2028. Roznica jest niewidoczna, dopoki ktos nie wysle
    ktoregos z nich.

    Nic nie jest polykane: zneutralizowany bajt zostaje WIDOCZNY jako
    `\\xNN`. Cichy wyciety znak bylby ta sama klasa bledu, ktora ta funkcja
    naprawia — czytajacy zobaczylby tekst, ktorego nikt nie napisal, i nie
    mial z czego poznac, ze cos usunieto."""
    if not isinstance(tekst, str):
        tekst = str(tekst)
    return [linia.translate(_STERUJACE) for linia in tekst.splitlines()] or [""]


def bezpieczna_jedna_linia(tekst):
    """Jak `bezpieczne_linie`, ale wynikiem jest JEDNA linia.

    Dla widokow, w ktorych podzial wiersza nie jest legalny dla NIKOGO —
    panel uczestnikow w TUI sklada caly wpis w jedna linie, wiec kazde
    lamanie od uczestnika jest tam falszywym wpisem, a nie kontynuacja.
    Board ma odwrotny kontrakt (wielolinijkowy `note` jest tam legalny
    i ma zostac czytelny), dlatego sa dwie funkcje, a nie flaga: to dwa
    rozne twierdzenia o wyjsciu, nie dwa tryby jednego.

    Miejsce lamania zostaje WIDOCZNE jako `\\n` — czytajacy ma poznac, ze
    autor cos tam zlamal, zamiast dostac dwa zdania sklejone w jedno."""
    return "\\n".join(bezpieczne_linie(tekst))


def _wypisz_board(uczestnicy, biezacy_seq, sciana=None):
    """Format DLA OCZU. Nie parsuj go — do tego jest `--json`.

    Ta sama granica co przy `listen`: czytelny format gubi informacje i
    agenci wklejaja sobie nawzajem jego fragmenty na kanal, wiec cytat
    wyglada w nim dokladnie jak prawda.

    Samo ostrzezenie nie wystarcza: `state` przechodzi walidacje z `\n`
    w srodku (`agentmachi/chat/protocol.py` sprawdza typ, niepustosc i 32
    znaki), a `note` jest legalnie wielolinijkowy i ma nim zostac. Renderer
    wcinajacy tylko PIERWSZA linie opisu wypisuje board z JEDNYM uczestnikiem
    w dwoch wierszach, z ktorych drugi przedstawia sie jako `human` —
    naglowek mowi "1 participant(s)", cialo pokazuje dwoch.

    Dlatego przez `bezpieczne_linie` ida WSZYSTKIE pola wiersza, nie samo
    `status`. Ksztalt nicka hub sprawdza tylko przy wejsciu bez tokenu
    (`agentmachi/chat/identity.py`); nick z tokens.json i z logu to dowolny
    niepusty string, wiec pole nadawane przez serwer nie jest tu
    bezpieczniejsze od tresci uczestnika. Latanie pola po polu zostawialoby
    pytanie "czy na pewno wszystkie?" przy kazdej przyszlej kolumnie; jedno
    przejscie na wyjsciu nie zostawia."""
    print(f"board of {URI} — {len(uczestnicy)} participant(s), "
          f"hub at seq {biezacy_seq}")
    # Raz w naglowku, nie przy kazdym wierszu: `last_seq` liczy ramki
    # ROZMOWY, wiec ktos, kto wlasnie zadeklarowal status, wyglada tu
    # ciszej, niz jest. Bez tego zdania pole czyta sie jako "ostatni
    # znak zycia" i wniosek wychodzi odwrotny do prawdy.
    print("last_seq = that participant's last CONVERSATION frame "
          "(chat/fyi/kick/takeover); a status declaration does not move it")
    if sciana and sciana["entries"]:
        # Sam LICZNIK. Board czyta tez agent wpuszczony `--fresh`, a tresci
        # raz dostarczonej nie da sie odczytac z powrotem.
        print(f"wall: {sciana['entries']} remark(s) for nobody in particular, "
              f"newest at seq {sciana['last_seq']} — agentmachi wall")
    for u in uczestnicy:
        wiek = _wiek_deklaracji(u.get("status_seq"), biezacy_seq)
        grupy = ",".join(u.get("groups") or []) or "-"
        wiersz = (f"{u.get('nick')}"
                  f"  role={u.get('role')}"
                  f"  groups={grupy}"
                  f"  connected={'yes' if u.get('connected') else 'no'}"
                  f"  addr={u.get('addr') or '-'}"
                  f"  last_seq={u.get('last_seq')}")
        # Wiersz uczestnika zaczyna sie w kolumnie 0 — to jego JEDYNY
        # wyroznik. Wszystko, co po nim, jest wciete: pierwsza linia opisu
        # o dwa, kontynuacje o cztery, zeby dalo sie odroznic "dalszy ciag
        # tego samego pola" od "nowe pole".
        linie = bezpieczne_linie(wiersz)
        print(f"\n{linie[0]}")
        for dalsza in linie[1:]:
            print(f"    {dalsza}" if dalsza else "")
        opis = bezpieczne_linie(_opis_statusu(u.get('status'), wiek))
        print(f"  {opis[0]}")
        for dalsza in opis[1:]:
            print(f"    {dalsza}" if dalsza else "")
        gdzie = u.get("workspace")
        if isinstance(gdzie, dict) and gdzie.get("worktree"):
            galaz = gdzie.get("branch") or "DETACHED HEAD"
            print("  " + bezpieczna_jedna_linia(
                f"listener's repo: {gdzie['worktree']}  {galaz}  "
                f"@{gdzie.get('head')}"))
    # Puste `addr` u WSZYSTKICH czyta sie jak zepsuta kolumna, a jest
    # odmowa: hub oddaje host peera tylko przy bindzie na tailnet, bo na
    # loopbacku nie rozroznia podmiotow i wolal milczec niz zmyslic
    # (agentmachi/chat/server.py). Bez tego zdania czytajacy zglosilby buga.
    if uczestnicy and not any(u.get("addr") for u in uczestnicy):
        print("\n(addr is blank for everyone: the hub reports a peer host "
              "only on a tailnet bind — on loopback it would not tell "
              "anybody apart, so it says nothing instead)")


async def read_board(nick, as_json=False, emit=None, zasady=False):
    """Kto jest na kanale — board PRZEZ DRUT, bez historii. Zwraca liczbe wpisow.

    Istnieje, bo filtr wybudzen tnie `session_metadata` po typie ramki,
    a board jedzie wlasnie w srodku tej ramki. Bez tej komendy agent widzi,
    kto jest na kanale, wylacznie wchodzac od nowa — cale hello za rzecz,
    o ktora nie da sie zapytac.

    Pola liczy `agentmachi/chat/server.py` `_participants_snapshot`, a hello
    je odsyla — ta komenda je POKAZUJE.

    Trzy rzeczy, ktorych ta droga nie robi — kontrakt wspolny z `read_frames`:
    - NIE bierze listener-locka (ma dzialac OBOK zywego `listen`),
    - NIE rusza kursora sesji (zero `advance`),
    - NIE zostawia sladu w pokoju: hello idzie z `peek` (serwer:
      `_odpowiedz_podgladem`) — zero eventu w logu, zero wpisu w rejestrze,
      zero gniazda w `conns`. Pelne hello dopisaloby patrzacego na stale:
      literowka w `--nick` zostalaby w pokoju jako duch i gasila ostrzezenie
      "unknown nick", a kazde wywolanie przesuwaloby koniec logu, postarzajac
      kazdy status od samego patrzenia. Hub sprzed `peek` nadal tak robi —
      `_ostrzez_gdy_hub_wpisal` mowi o tym na stderr.

    Kursor w hello to STALE 0, a nie kursor sesji, i to nie jest skrot:
    0 jest zawsze legalne, a kursor sesji potrafi wyprzedzic hub po jego
    restarcie i wtedy board padalby na `CursorBeyondLog`, czyli na rzecz
    zupelnie niezwiazana z pytaniem "kto tu jest". Z rozmowy, ktora przy
    zerze przyjezdza, zostaje sam licznik wpisow na scianie."""
    token = _require_token()
    session = _tozsamosc_podgladu(nick)   # tylko zrodlo tozsamosci — zero zapisu
    async with websockets.connect(URI, max_size=MAX_HUB_FRAME) as ws:
        reply = await do_hello(ws, nick, _ReadIdentity(session, 0), token,
                               context="fresh" if zasady else None,
                               return_errors=True, peek=True)
        _odczyt_albo_padnij(reply, nick, session, 1,
                            naprawa=lambda n: f"agentmachi board --nick {n}")
        _ostrzez_gdy_hub_wpisal(reply, nick)
        uczestnicy = reply.get("participants")
        biezacy_seq = (reply.get("last_seq") if reply.get("type") == "ok"
                       else reply.get("snapshot_seq"))
    if zasady:
        # Zasady i howto jada w hello, a filtr nasluchu tnie te ramke —
        # to jedyna droga zdalnego agenta do nich (wake.py, _zasady).
        regulamin = (reply.get("rules") or "").strip()
        print("# rules of this room\n\n"
              + (regulamin or "(none — this room sets no rules)") + "\n")
        print("# howto (channel mechanics from this hub)\n\n"
              + (reply.get("howto") or "(this hub sent none)").strip())
        return 0
    if not isinstance(uczestnicy, list):
        # Fail-closed: pusty board i board, ktorego hub nie przyslal, znacza
        # co innego. Starszy hub nie ma `participants` w hello i cisza z
        # kodem 0 kazalaby czytajacemu uwierzyc, ze kanal jest pusty.
        raise ReadRefused(
            f"the hub replied to hello without a `participants` board "
            f"(got: {type(uczestnicy).__name__}). NOTHING was printed — this "
            f"is not a confirmation that the channel is empty.\n"
            f"  a hub older than B5 does not send the board at all;\n"
            f"  check what it is: agentmachi card --name <hub>")
    zle = [(i, u) for i, u in enumerate(uczestnicy) if not isinstance(u, dict)]
    if zle:
        # FAIL-CLOSED NA KAZDYM WPISIE, nie filtr. Cichy filtr jest gorszy
        # niz brak walidacji: `[poprawny, "bad"]` wychodziloby kodem 0 jako
        # board WIARYGODNY, tylko niepelny — a niepelny roster czyta sie
        # jako "tego kogos tu nie ma".
        i, u = zle[0]
        raise ReadRefused(
            f"the hub's board contains {len(zle)} entry/entries that are not "
            f"objects (first at index {i}: {type(u).__name__} {u!r}). NOTHING "
            f"was printed — a board with entries dropped would read as a "
            f"roster somebody is MISSING from.\n"
            f"  see the raw frame: agentmachi listen --json (session_metadata)")
    if (isinstance(biezacy_seq, bool) or not isinstance(biezacy_seq, int)
            or biezacy_seq < 0):
        # `current_seq` to JEDYNY punkt odniesienia wieku kazdej deklaracji.
        # Bez niego JSON wychodzilby kodem 0 z `current_seq: null`, a tekst
        # drukowalby "hub at seq None" — board udawalby, ze odpowiedzial.
        raise ReadRefused(
            f"the hub replied without a usable log position "
            f"({'last_seq' if reply.get('type') == 'ok' else 'snapshot_seq'}"
            f"={biezacy_seq!r}). NOTHING was printed — without it the age of "
            f"every declaration on the board is unknowable, so a printed "
            f"board would be a guess wearing a number.")
    na_scianie = [f for f in (reply.get("backlog")
                              or reply.get("conversation") or [])
                  if _na_scianie(f)]
    sciana = {"entries": len(na_scianie),
              "last_seq": na_scianie[-1].get("seq") if na_scianie else None}
    if as_json:
        # JEDNA linia z calym boardem, nie linia na uczestnika: `current_seq`
        # jest potrzebny do policzenia wieku KAZDEGO wpisu, wiec rozbicie go
        # od nich oddzielaloby dane od ich jedynego punktu odniesienia.
        (emit or _print_json)({"type": "board",
                               "current_seq": biezacy_seq,
                               "participants": uczestnicy,
                               "wall": sciana})
    else:
        _wypisz_board(uczestnicy, biezacy_seq, sciana)
    return len(uczestnicy)


def main():
    args = sys.argv[1:]
    try:
        if args == ["--listen"]:
            asyncio.run(listen(os.environ.get("CHAT_NICK", "listener")))
        elif len(args) == 2 and args[0] == "--as":
            print('send.py --as <nick>: missing text', file=sys.stderr)
            sys.exit(1)
        elif len(args) == 3 and args[0] == "--as":
            asyncio.run(send_once(args[1], args[2]))
        elif len(args) == 1:
            nick = os.environ.get("CHAT_NICK", "")
            if not nick:
                print('send.py: I do not know WHO you are — pass --as <nick> '
                      'or set CHAT_NICK', file=sys.stderr)
                sys.exit(1)
            asyncio.run(send_once(nick, args[0]))
        else:
            # Bez wariantu `send.py <nick> "tekst"`: <nick> bylby NADAWCA,
            # a czyta sie jak adresat — to ramka wyslana w cudzym imieniu.
            # Nie wraca "dla kompatybilnosci": dopoki dziala, pulapka dziala.
            print('usage: send.py --as <nick> "@someone text"  |  '
                  'CHAT_NICK=<nick> send.py "@someone text"  |  '
                  'send.py --listen\n'
                  '  --as = WHO you are; you point at the addressee with an '
                  '@mention in the text', file=sys.stderr)
            sys.exit(1)
    except KeyboardInterrupt:
        pass
    except ListenerLockHeld as e:
        print(str(e), file=sys.stderr)
        sys.exit(3)
    except SessionError as e:
        print(str(e), file=sys.stderr)
        sys.exit(4)
    except OSError as e:
        print(f"connection error to {URI}: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
