"""Testy integracyjne agentmachi/chat/server.py: hello/auth, generation przypieta do
socketu, backlog/resync, echo po nicku, wzmianki, grupy adresowe,
snapshot+restart, replay result-based, pasywny board.

Serwer per-test na porcie 8891+ (nie 8765 — PoC A na roocie repo).
"""
import asyncio
import hashlib
import json
import socket
import time
from pathlib import Path

import pytest
import websockets
from websockets.exceptions import ConnectionClosed

from agentmachi.chat import protocol
from agentmachi.chat.identity import AuthError
from agentmachi.chat.server import ChatServer

TOKENS = {
    "alfa": "ta",                                                     # stary format (kompat)
    "beta": {"token": "tb", "role": "agent", "groups": ["workers"]},   # H: grupy z configu
    "emil": {"token": "te", "role": "human", "groups": []},            # H: rola z configu
    "gamma": {"token": "tg", "role": "agent", "groups": ["workers"]},
    "delta": "td",                                                    # nie w zadnej grupie
}


def _free_port():
    # Efemeryczny port per proces pytest — tercet review'uje rownolegle na
    # jednym repo, staly port dawal falszywe "address already in use".
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("localhost", 0))
    port = s.getsockname()[1]
    s.close()
    return port


PORT = _free_port()


@pytest.fixture()
def srv(tmp_path):
    async def _run(coro):
        server = ChatServer(data_dir=tmp_path, tokens=TOKENS, port=PORT,
                             )
        await server.start()
        try:
            return await asyncio.wait_for(coro(server), timeout=10)
        finally:
            await server.stop()
    return _run


async def hello(nick, token, instance="i1", last_seq=0, role="agent",
                groups=None, context=None):
    ws = await websockets.connect(f"ws://localhost:{PORT}")
    ramka = {"type": "hello", "from": nick, "ts": 0.0,
             "instance_id": instance, "token": token,
             "last_seq": last_seq, "role": role, "groups": groups or []}
    if context is not None:
        ramka["context"] = context
    await ws.send(json.dumps(ramka))
    reply = json.loads(await ws.recv())
    return ws, reply


async def recv(ws, timeout=2.0):
    """Odbierz nastepna ramke, POMIJAJAC efemeryczne presence (serwer pcha
    je do humanow przy kazdym wejsciu/wyjsciu — to szum dla asercji)."""
    while True:
        frame = json.loads(await asyncio.wait_for(ws.recv(), timeout))
        if isinstance(frame, dict) and frame.get("type") == "presence":
            continue
        return frame


CARD = {"goal": "x", "acceptance": "y", "verify": "true", "files": [],
        "head": "h", "brief": "b"}


# -- Step 1 (adaptowane: hello niesie teraz opcjonalnie groups) -------------

def test_hello_auth_and_generation(srv):
    async def scenario(server):
        ws, reply = await hello("alfa", "ta")
        assert reply["type"] == "ok" and reply["generation"] == 1
        bad = await websockets.connect(f"ws://localhost:{PORT}")
        await bad.send(json.dumps({"type": "hello", "from": "alfa", "ts": 0.0,
                                   "instance_id": "x", "token": "ZLY",
                                   "last_seq": 0}))
        err = json.loads(await bad.recv())
        assert err["type"] == "error"
        await ws.close()
    asyncio.run(srv(scenario))


def test_mention_routing_and_echo_suppression(srv):
    async def scenario(server):
        a1, _ = await hello("alfa", "ta")            # dwa sockety alfy —
        a2, _ = await hello("alfa", "ta")            # zaden nie dostanie echa
        b, _ = await hello("beta", "tb")
        g, _ = await hello("gamma", "tg")
        await a1.send(json.dumps({"type": "chat", "from": "alfa", "ts": 1.0,
                                  "text": "@beta patrz"}))
        got = await recv(b)
        assert got["text"] == "@beta patrz" and got["seq"] >= 1
        for ws in (a1, a2, g):                        # gamma niewspomniana
            with pytest.raises(asyncio.TimeoutError):
                await recv(ws, timeout=0.4)
        for ws in (a1, a2, b, g):
            await ws.close()
    asyncio.run(srv(scenario))


def test_human_gets_everything_live(srv):
    async def scenario(server):
        h, _ = await hello("emil", "te", role="human")
        a, _ = await hello("alfa", "ta")
        await a.send(json.dumps({"type": "chat", "from": "alfa", "ts": 1.0,
                                 "text": "bez wzmianki"}))
        got = await recv(h)
        assert got["text"] == "bez wzmianki"
        await h.close(); await a.close()
    asyncio.run(srv(scenario))


def test_reconnect_resumes_from_last_seq(srv):
    async def scenario(server):
        a, _ = await hello("alfa", "ta")
        await a.send(json.dumps({"type": "chat", "from": "alfa", "ts": 1.0,
                                 "text": "@beta jeden"}))
        await a.send(json.dumps({"type": "chat", "from": "alfa", "ts": 2.0,
                                 "text": "@beta dwa"}))
        await asyncio.sleep(0.2)                      # niech serwer zapisze
        b, reply = await hello("beta", "tb", last_seq=0)
        texts = [f["text"] for f in reply["backlog"] if f["type"] == "chat"]
        assert texts == ["@beta jeden", "@beta dwa"]
        # (A) hello jest teraz sam logowanym eventem — wlasne hello nie jest
        # widoczne we WLASNYM backlogu (liczonym przed jego zalogowaniem),
        # wiec poprawny kursor do wznowienia to reply["last_seq"] podany
        # przez serwer, nie ostatni wpis backlogu (ktory moze nie
        # odzwierciedlac eventow "niewidocznych dla siebie samego")
        last = reply["last_seq"]
        b2, reply2 = await hello("beta", "tb", last_seq=last)
        assert reply2["backlog"] == []                # nic nowego
        for ws in (a, b, b2):
            await ws.close()
    asyncio.run(srv(scenario))


def test_too_old_cursor_gets_resync_required(srv):
    async def scenario(server):
        a, _ = await hello("alfa", "ta")
        for i in range(3):
            await a.send(json.dumps({"type": "chat", "from": "alfa",
                                     "ts": float(i), "text": f"@beta {i}"}))
        await asyncio.sleep(0.2)
        server.snapshot()                              # kompakcja logu
        b, reply = await hello("beta", "tb", last_seq=1)  # kursor sprzed snapshotu
        assert reply["type"] == "resync_required"
        assert reply["snapshot_seq"] >= 3
        assert "state" in reply                        # spojny snapshot stanu
        await a.close(); await b.close()
    asyncio.run(srv(scenario))


def test_two_resyncing_reconnects_do_not_leapfrog_snapshots_forever(srv):
    """ZLAPANE NA ZYWYM HUBIE przez dwa watki Codexa (agent3/agent4).

    Oba uzywaly ``listen --once`` i po resyncu wracaly z trwalym kursorem.
    Kazde kolejne hello robilo jednak NOWY snapshot juz po swoim evencie
    hello, wiec kursor drugiego klienta natychmiast stawal sie o jeden za
    stary. A i B mogly tak na przemian dostawac ``resync_required`` bez
    konca; zaden wait nigdy nie zostawal na sockecie, zeby faktycznie
    nasluchiwac.

    Reconnect tej samej instancji nie zmienia trwalego stanu Registry. Gdy
    stan z drutu jest identyczny z ostatnim snapshotem na dysku, resync moze
    dostac swieza etykiete kursora bez kolejnej globalnej kompakcji. Po
    jednym takim dogonieniu oba klienty musza wejsc zwykla sciezka ``ok``.
    """
    async def scenario(server):
        a0, _ = await hello("alfa", "ta", instance="ia")
        b0, _ = await hello("beta", "tb", instance="ib")
        await a0.close(); await b0.close()
        server.snapshot()
        snapshot_przed = server.log.snapshot_seq

        kursory = {"alfa": 0, "beta": 0}
        typy = {"alfa": [], "beta": []}
        for nick, token, instance in (
                ("alfa", "ta", "ia"), ("beta", "tb", "ib"),
                ("alfa", "ta", "ia"), ("beta", "tb", "ib")):
            ws, reply = await hello(
                nick, token, instance=instance, last_seq=kursory[nick])
            typy[nick].append(reply["type"])
            kursory[nick] = reply.get("snapshot_seq", reply.get("last_seq"))
            await ws.close()

        assert typy == {
            "alfa": ["resync_required", "ok"],
            "beta": ["resync_required", "ok"],
        }
        assert server.log.snapshot_seq == snapshot_przed, \
            "bezmutacyjne reconnecty nie moga przesuwac globalnej kompakcji"

    asyncio.run(srv(scenario))


# -- Nowe: hello zwraca regulamin (rules.md), jesli istnieje ---------------

def test_hello_returns_rules_when_present(srv):
    async def scenario(server):
        text = "badz mily\n"
        (server.log.dir / "rules.md").write_text(text)
        ws, reply = await hello("alfa", "ta")
        assert reply["rules"] == text
        assert reply["rules_hash"] == hashlib.sha256(text.encode()).hexdigest()
        await ws.close()
    asyncio.run(srv(scenario))


def test_hello_no_rules_field_when_file_absent(srv):
    async def scenario(server):
        ws, reply = await hello("alfa", "ta")
        assert "rules" not in reply
        assert "rules_hash" not in reply
        await ws.close()
    asyncio.run(srv(scenario))


# -- F5 (B5): onboarding w PROTOKOLE. Agent na golym sockecie nie ma repo
# ani plikow projektu — jedyne, co ma, to odpowiedz na hello. Howto musi
# przyjsc ta sama droga co rules, inaczej kazdy nowy agent zaczyna od
# zgadywania (zmierzone w dogfoodzie B5: godzina straty na nasluchu).

def test_hello_returns_howto_when_present(srv):
    async def scenario(server):
        text = "adres: ws://host:8767\nnasluch: Monitor persistent\n"
        (server.log.dir / "howto.md").write_text(text)
        ws, reply = await hello("alfa", "ta")
        assert reply["howto"] == text
        await ws.close()
    asyncio.run(srv(scenario))


def test_hello_no_howto_field_when_file_absent(srv):
    async def scenario(server):
        ws, reply = await hello("alfa", "ta")
        assert "howto" not in reply
        await ws.close()
    asyncio.run(srv(scenario))


# -- Nowe: grupy adresowe (aneks v2, kontrakt codexa) ------------------------

def test_group_mention_wakes_exact_members(srv):
    async def scenario(server):
        b, _ = await hello("beta", "tb", groups=["workers"])
        g, _ = await hello("gamma", "tg", groups=["workers"])
        a, _ = await hello("alfa", "ta")
        await a.send(json.dumps({"type": "chat", "from": "alfa", "ts": 1.0,
                                 "text": "$workers hej"}))
        got_b = await recv(b)
        got_g = await recv(g)
        assert got_b["text"] == "$workers hej"
        assert got_g["text"] == "$workers hej"
        for ws in (a, b, g):
            await ws.close()
    asyncio.run(srv(scenario))


def test_group_mention_does_not_wake_non_members(srv):
    async def scenario(server):
        b, _ = await hello("beta", "tb", groups=["workers"])
        d, _ = await hello("delta", "td")             # nie nalezy do grupy
        a, _ = await hello("alfa", "ta")
        await a.send(json.dumps({"type": "chat", "from": "alfa", "ts": 1.0,
                                 "text": "$workers tylko dla czlonkow"}))
        got_b = await recv(b)
        assert got_b["text"] == "$workers tylko dla czlonkow"
        with pytest.raises(asyncio.TimeoutError):
            await recv(d, timeout=0.4)
        for ws in (a, b, d):
            await ws.close()
    asyncio.run(srv(scenario))


def test_group_membership_survives_reconnect(srv):
    async def scenario(server):
        b1, _ = await hello("beta", "tb", instance="i1", groups=["workers"])
        await b1.close()
        await asyncio.sleep(0.1)
        b2, _ = await hello("beta", "tb", instance="i2", groups=["workers"])
        a, _ = await hello("alfa", "ta")
        await a.send(json.dumps({"type": "chat", "from": "alfa", "ts": 1.0,
                                 "text": "$workers ping po reconnect"}))
        got = await recv(b2)
        assert got["text"] == "$workers ping po reconnect"
        await a.close(); await b2.close()
    asyncio.run(srv(scenario))


def test_unknown_group_yields_error_no_silent_broadcast(srv):
    async def scenario(server):
        b, _ = await hello("beta", "tb")
        g, _ = await hello("gamma", "tg")
        a, _ = await hello("alfa", "ta")
        await a.send(json.dumps({"type": "chat", "from": "alfa", "ts": 1.0,
                                 "text": "@beta hej $upiory"}))
        err = await recv(a)                            # nadawca dostaje error
        assert err["type"] == "error"
        got_b = await recv(b)                           # @beta dziala normalnie
        assert got_b["text"] == "@beta hej $upiory"
        with pytest.raises(asyncio.TimeoutError):        # zero cichego broadcastu
            await recv(g, timeout=0.4)
        for ws in (a, b, g):
            await ws.close()
    asyncio.run(srv(scenario))


# -- Nowe: stary socket po takeover odrzucany --------------------------------

def test_takeover_leaves_trace_for_human_and_survives_compaction(srv):
    """F3 (B5): wyparcie nicka musi zostawic SLAD, nie ciche zniknięcie.

    Repro z dogfoodu: agent zostal wyparty przez wlasne drugie polaczenie,
    dla reszty kanalu nadal byl "connected", a jego nasluch juz nic nie
    slyszal. Nikt nie wiedzial, dlaczego zamilkl. Slad idzie na zywo do
    ludzi (jak presence — to oni reaguja) i ZOSTAJE w logu, bo pytanie
    "dlaczego zamilkl" pada dopiero po fakcie, czesto po kompakcji.
    """
    async def scenario(server):
        h, _ = await hello("emil", "te", role="human")
        a1, r1 = await hello("alfa", "ta", instance="i1")
        assert r1["generation"] == 1

        a2, r2 = await hello("alfa", "ta", instance="i2")   # wyparcie
        assert r2["generation"] == 2

        mark = await recv(h)
        assert mark["type"] == "takeover"
        assert mark["nick"] == "alfa"
        assert mark["previous_generation"] == 1 and mark["generation"] == 2
        # Zmienil sie JEZYK komunikatu, nie kontrakt.
        assert "took over" in mark["text"]

        # slad przezywa kompakcje i wraca agentowi w 'conversation'
        server.snapshot()
        _b, reply = await hello("beta", "tb", instance="swiezy", last_seq=0)
        assert reply["type"] == "resync_required"
        traces = [f for f in reply["conversation"] if f["type"] == "takeover"]
        assert [t["nick"] for t in traces] == ["alfa"]
        for ws in (h, a2, _b):
            await ws.close()
    asyncio.run(srv(scenario))


def test_first_hello_is_not_a_takeover(srv):
    """Pierwsze polaczenie nikogo nie wypiera — zaden slad nie moze powstac
    (inaczej kazde wejscie na kanal produkowaloby falszywy alarm)."""
    async def scenario(server):
        h, _ = await hello("emil", "te", role="human")
        await hello("alfa", "ta", instance="i1")
        with pytest.raises(asyncio.TimeoutError):
            await recv(h, timeout=0.4)
        await h.close()
    asyncio.run(srv(scenario))


def test_stale_socket_rejected_after_takeover(srv):
    # (C) od tego fixu takeover zamyka stary socket NATYCHMIAST przy hello —
    # a1 dostaje error+close, zanim zdazy cokolwiek wyslac (patrz tez
    # test_takeover_closes_old_socket_immediately_before_it_sends_anything
    # nizej, ktory sprawdza to explicite jako repro C).
    async def scenario(server):
        a1, reply1 = await hello("alfa", "ta", instance="i1")
        assert reply1["generation"] == 1
        b, _ = await hello("beta", "tb")
        a2, reply2 = await hello("alfa", "ta", instance="i2")  # takeover
        assert reply2["generation"] == 2
        err = await recv(a1)                              # error natychmiast, bez wysylki
        assert err["type"] == "error"
        with pytest.raises(websockets.exceptions.ConnectionClosed):
            await a1.send(json.dumps({"type": "chat", "from": "alfa", "ts": 1.0,
                                      "text": "@beta ze starego socketu"}))
        with pytest.raises(asyncio.TimeoutError):        # nic nie dotarlo do beta
            await recv(b, timeout=0.4)
        # nowy socket dziala normalnie
        await a2.send(json.dumps({"type": "chat", "from": "alfa", "ts": 2.0,
                                  "text": "@beta z nowego socketu"}))
        got = await recv(b)
        assert got["text"] == "@beta z nowego socketu"
        for ws in (a2, b):
            await ws.close()
    asyncio.run(srv(scenario))


# -- A2 (laka-nie-obora): inbound task_*/heartbeat WYCIETE — czyste odrzucenie

def test_inbound_task_new_rejected_cleanly_server_stays_live(srv):
    # Step 5b A2: po wycieciu wejscia task_new wpada w dispatcher `else` ->
    # czysty error (nieoczekiwany typ), serwer NIE crashuje, nic nie zapisuje,
    # a chat i status dzialaja dalej. Kodyfikuje runtime-check zamiast ustnej
    # weryfikacji ze serwer przezyl.
    async def scenario(server):
        a, _ = await hello("alfa", "ta")
        b, _ = await hello("beta", "tb")
        before = server.log.last_seq
        await a.send(json.dumps({"type": "task_new", "from": "alfa", "ts": 0.0,
                                 "command_id": "n1", "card": CARD}))
        err = await recv(a)
        assert err["type"] == "error"                  # odrzucone, nie crash
        assert server.log.last_seq == before            # task_new NIE zapisany

        # serwer zyje: chat dochodzi do drugiego uczestnika
        await a.send(json.dumps({"type": "chat", "from": "alfa", "ts": 1.0,
                                 "text": "@beta wciaz zyje"}))
        got = await recv(b)
        assert got["text"] == "@beta wciaz zyje"

        # status tez dziala (board pasywny)
        await a.send(json.dumps({"type": "status", "from": "alfa", "ts": 2.0,
                                 "state": "working"}))
        await asyncio.sleep(0.05)
        assert server.status["alfa"]["state"] == "working"
        for ws in (a, b):
            await ws.close()
    asyncio.run(srv(scenario))


# -- Nowe: restart odtwarza registry po snapshocie --------------------------

def test_restart_restores_registry_after_snapshot(tmp_path):
    async def scenario():
        s1 = ChatServer(data_dir=tmp_path, tokens=TOKENS, port=PORT)
        await s1.start()
        ws, reply = await hello("alfa", "ta", instance="i1")
        assert reply["generation"] == 1
        s1.snapshot()
        await ws.close()
        await s1.stop()

        s2 = ChatServer(data_dir=tmp_path, tokens=TOKENS, port=PORT)
        assert s2.registry.generation_of("alfa") == 1

        await s2.start()
        try:
            ws2, reply2 = await hello("alfa", "ta", instance="i1")  # ten sam instance
            assert reply2["generation"] == 1          # nie bumpowane po restarcie
            ws3, reply3 = await hello("alfa", "ta", instance="i2")  # nowy instance
            assert reply3["generation"] == 2
            await ws2.close(); await ws3.close()
        finally:
            await s2.stop()
    asyncio.run(scenario())


# -- E: skalar/nie-dict JSON nie zabija handlera -----------------------------

@pytest.mark.parametrize("payload", ["42", '"x"', "[1,2,3]"])
def test_scalar_json_as_first_frame_gets_error_and_close(srv, payload):
    async def scenario(server):
        ws = await websockets.connect(f"ws://localhost:{PORT}")
        await ws.send(payload)
        err = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
        assert err["type"] == "error"
        with pytest.raises(websockets.exceptions.ConnectionClosed):
            await asyncio.wait_for(ws.recv(), timeout=1.0)
    asyncio.run(srv(scenario))


@pytest.mark.parametrize("payload", ["42", '"x"', "[1,2,3]"])
def test_scalar_json_after_hello_does_not_kill_handler(srv, payload):
    async def scenario(server):
        a, _ = await hello("alfa", "ta")
        await a.send(payload)
        err = await recv(a)
        assert err["type"] == "error"
        # handler wciaz zyje — kolejna poprawna ramka dziala normalnie
        b, _ = await hello("beta", "tb")
        await a.send(json.dumps({"type": "chat", "from": "alfa", "ts": 1.0,
                                 "text": "@beta wciaz zyje"}))
        got = await recv(b)
        assert got["text"] == "@beta wciaz zyje"
        await a.close(); await b.close()
    asyncio.run(srv(scenario))


# -- D: pola autorytatywne wszedzie (seq/generation/groups/from/role) -------

def test_forged_authoritative_fields_stripped_from_chat_frame(srv):
    async def scenario(server):
        a, _ = await hello("alfa", "ta")
        b, _ = await hello("beta", "tb")
        await a.send(json.dumps({"type": "chat", "from": "mallory", "ts": 1.0,
                                 "text": "@beta hej", "generation": 999,
                                 "groups": ["forged"], "seq": 999, "role": "human"}))
        got = await recv(b)
        assert got["from"] == "alfa"           # nie mallory — tozsamosc z hello
        assert got["seq"] != 999 and got["seq"] >= 1
        assert "generation" not in got
        assert "groups" not in got
        assert "role" not in got
        logged = server.log.events_after(0)[-1]
        assert logged["from"] == "alfa"
        assert "generation" not in logged
        assert "groups" not in logged
        assert "role" not in logged
        await a.close(); await b.close()
    asyncio.run(srv(scenario))


# -- H: role/grupy z configu serwera (decyzja tercetu) -----------------------

def test_declared_role_human_in_hello_is_ignored_no_live_feed(srv):
    async def scenario(server):
        # alfa jest w TOKENS starym formatem -> role serwerowa "agent",
        # mimo ze w hello deklaruje "human"
        a, _ = await hello("alfa", "ta", role="human")
        b, _ = await hello("beta", "tb")
        await b.send(json.dumps({"type": "chat", "from": "beta", "ts": 1.0,
                                 "text": "bez wzmianki o alfie"}))
        with pytest.raises(asyncio.TimeoutError):
            await recv(a, timeout=0.4)
        await a.close(); await b.close()
    asyncio.run(srv(scenario))


def test_declared_groups_in_hello_are_ignored_not_member_of_declared_group(srv):
    async def scenario(server):
        # alfa (stary format, bez skonfigurowanych grup) deklaruje w hello
        # przynaleznosc do $admin — deklaracja jest tylko do walidacji,
        # nie rejestruje alfy w zadnej grupie
        a, _ = await hello("alfa", "ta", groups=["admin"])
        c, _ = await hello("delta", "td")
        await c.send(json.dumps({"type": "chat", "from": "delta", "ts": 1.0,
                                 "text": "$admin hej"}))
        err = await recv(c)                     # nieznana grupa (nikt jej realnie nie ma)
        assert err["type"] == "error"
        with pytest.raises(asyncio.TimeoutError):
            await recv(a, timeout=0.4)
        await a.close(); await c.close()
    asyncio.run(srv(scenario))


# -- C: takeover odcina stary socket NATYCHMIAST, nie dopiero po jego ramce --

def test_takeover_closes_old_socket_immediately_before_it_sends_anything(srv):
    async def scenario(server):
        a1, reply1 = await hello("alfa", "ta", instance="i1")
        b, _ = await hello("beta", "tb")
        # takeover — a1 NIC jeszcze nie wyslal po hello, a mimo to ma
        # dostac error i zostac zamknietym NATYCHMIAST przy tym hello
        a2, reply2 = await hello("alfa", "ta", instance="i2")
        assert reply2["generation"] == reply1["generation"] + 1
        err = await recv(a1, timeout=1.0)
        assert err["type"] == "error"
        with pytest.raises(websockets.exceptions.ConnectionClosed):
            await asyncio.wait_for(a1.recv(), timeout=1.0)   # socket faktycznie zamkniety
        await b.send(json.dumps({"type": "chat", "from": "beta", "ts": 1.0,
                                 "text": "@alfa hej"}))
        got = await recv(a2)
        assert got["text"] == "@alfa hej"        # tylko nowy socket dostaje
        await a2.close(); await b.close()
    asyncio.run(srv(scenario))


# -- B: resync spojny — snapshot_seq etykieta musi pasowac do zwroconego state

def test_resync_snapshot_seq_matches_returned_fresh_state(srv):
    async def scenario(server):
        a, _ = await hello("alfa", "ta")
        await a.send(json.dumps({"type": "fyi", "from": "alfa", "ts": 0.0,
                                 "text": "seed"}))    # cokolwiek w logu przed snapshotem
        await asyncio.sleep(0.1)
        server.snapshot()                          # snapshot WCZESNIE (etykieta by byla stara)
        # trwaly status PO snapshotcie — etykieta snapshot_seq musi go objac
        await a.send(json.dumps({"type": "status", "from": "alfa", "ts": 0.0,
                                 "state": "working", "subject": "audyt"}))
        await asyncio.sleep(0.05)
        # kursor sprzed WSZYSTKICH powyzszych eventow -> resync_required
        b, reply = await hello("beta", "tb", last_seq=0)
        assert reply["type"] == "resync_required"
        # (B) etykieta snapshot_seq MUSI odzwierciedlac faktyczny, swiezy
        # stan (status juz w srodku), nie stara wartosc sprzed niego
        assert reply["snapshot_seq"] == server.log.last_seq
        # (A4) resync wire state = DOKLADNIE stan trwaly (queue wyciete,
        # status dodane — kiedys wire pomijal status).
        #
        # Bylo tu `set(state) == {"registry", "status"}`. Kontraktem A4 jest
        # "drut niesie TO SAMO, co przezywa kompakcje" — a zamrozona lista
        # nazw to tylko jego OWCZESNA pisownia. Gdy 2026-08-07 doszlo
        # `status_seq` (data deklaracji ginela przy restarcie), literal
        # zaczal bronic czegos, czego kontrakt nie mowil: ze pol jest
        # dokladnie dwa. Porownanie ze `_stan_trwaly()` sprawdza sam
        # kontrakt, wiec nie zdezaktualizuje sie przy kolejnym polu — i jest
        # MOCNIEJSZE: literal przechodzil takze wtedy, gdy dysk i drut sie
        # rozjechaly, bo pilnowal drutu w oderwaniu od dysku.
        state = reply["state"]
        assert set(state) == set(server._stan_trwaly()), \
            "drut rozjechal sie ze stanem zapisywanym na dysk"
        assert "queue" not in state, "martwa kolejka wrocila na drut"
        assert state["status"]["alfa"]["subject"] == "audyt"
        assert state["status_seq"]["alfa"] >= 1, \
            "deklaracja bez daty — patrz agentmachi/chat/server.py, self.status_seq"
        assert "alfa" in state["registry"]["gen"]
        # replay od zwroconego snapshot_seq nie dubluje niczego juz w state
        assert server.log.events_after(reply["snapshot_seq"]) == []
        await a.close(); await b.close()
    asyncio.run(srv(scenario))


# -- A: crash-recovery — eventy po (ostatnim) snapshocie MUSZA sie odtworzyc

async def _crash_stop(server):
    """Symuluje crash: zamyka nasluch serwera BEZ wywolania snapshot()
    (w odroznieniu od server.stop(), ktory zawsze snapshotuje na koniec —
    to jest wlasnie sciezka, ktora maskowalaby brak replay w __init__)."""
    server._server.close()
    await server._server.wait_closed()


def test_crash_recovery_replays_events_after_snapshot_without_manual_snapshot(tmp_path):
    async def scenario():
        s1 = ChatServer(data_dir=tmp_path, tokens=TOKENS, port=PORT)
        await s1.start()
        ws, reply = await hello("alfa", "ta", instance="i1")
        assert reply["generation"] == 1
        # trwaly status jako event PO (braku) snapshotu — musi wrocic z replay
        await ws.send(json.dumps({"type": "status", "from": "alfa", "ts": 0.0,
                                  "state": "working", "subject": "audyt"}))
        await asyncio.sleep(0.05)
        await ws.close()
        await _crash_stop(s1)          # BEZ recznego/automatycznego snapshotu

        # "restart": nowy ChatServer nad tym samym data_dir, zero snapshotu
        # na dysku — caly stan musi wrocic z samego logu eventow (replay)
        assert not (Path(tmp_path) / "snapshot.json").exists()
        s2 = ChatServer(data_dir=tmp_path, tokens=TOKENS, port=PORT)
        assert s2.registry.generation_of("alfa") == 1     # hello -> registry z replay
        assert s2.status["alfa"]["subject"] == "audyt"    # status z replay
    asyncio.run(scenario())


def test_crash_recovery_snapshot_counter_seeded_from_replayed_events(tmp_path):
    async def scenario():
        s1 = ChatServer(data_dir=tmp_path, tokens=TOKENS, port=PORT)
        await s1.start()
        ws, _ = await hello("alfa", "ta", instance="i1")
        s1._append({"type": "fyi", "from": "alfa", "ts": 0.0, "text": "x"})
        events_on_disk = s1.log.last_seq
        await ws.close()
        await _crash_stop(s1)

        s2 = ChatServer(data_dir=tmp_path, tokens=TOKENS, port=PORT)
        # (A3) licznik snapshot-co-100 startuje od liczby eventow juz w logu,
        # nie od zera — inaczej po restarcie trzeba by 100 NOWYCH eventow
        # zanim serwer w ogole rozwazy pierwszy snapshot po starcie
        assert s2._events_since_snapshot == events_on_disk
    asyncio.run(scenario())


# -- (6) brak okna wycieku przy takeover (_close_stale_sockets) --------------

def test_close_stale_sockets_evicts_from_conns_before_first_await(tmp_path):
    async def scenario():
        server = ChatServer(data_dir=tmp_path, tokens=TOKENS, port=PORT,
                            )

        class FakeWS:
            def __init__(self):
                self.sent = []
                self.gate = asyncio.Event()

            async def send(self, data):
                await self.gate.wait()              # blokuje w oknie takeover
                self.sent.append(data)

            async def close(self, code=None, reason=None):
                pass

        fake = FakeWS()
        server.conns["beta"] = {fake}
        task = asyncio.ensure_future(server._close_stale_sockets("beta"))
        await asyncio.sleep(0.05)                    # dojdz do pierwszego await (send)
        # (6) synchroniczny discard juz sie wykonal — stale socket NIE jest w conns
        assert fake not in server.conns.get("beta", set())
        # rownolegly _send w oknie NIE dostarcza staremu socketowi
        await server._send("beta", {"type": "chat", "text": "x"})
        assert fake.sent == []                       # gate wciaz zamknieta, nic nie doszlo
        fake.gate.set()
        await task
    asyncio.run(scenario())


# -- (7) domkniecie kontraktu wejscia ---------------------------------------

def test_hello_role_must_be_str(srv):
    async def scenario(server):
        ws = await websockets.connect(f"ws://localhost:{PORT}")
        await ws.send(json.dumps({"type": "hello", "from": "alfa", "ts": 0.0,
                                  "instance_id": "i1", "token": "ta",
                                  "last_seq": 0, "role": []}))   # role nie-string
        err = json.loads(await asyncio.wait_for(ws.recv(), 2.0))
        assert err["type"] == "error"
        await ws.close()
    asyncio.run(srv(scenario))


def test_hello_role_empty_string_rejected(srv):
    # (Runda 6 #4) _validate_role akceptowal pusty string ("" jest str) — a
    # AGENTS.md wymaga typu I niepustosci. role="" -> error do nadawcy.
    async def scenario(server):
        ws = await websockets.connect(f"ws://localhost:{PORT}")
        await ws.send(json.dumps({"type": "hello", "from": "alfa", "ts": 0.0,
                                  "instance_id": "i1", "token": "ta",
                                  "last_seq": 0, "role": ""}))   # pusty role
        err = json.loads(await asyncio.wait_for(ws.recv(), 2.0))
        assert err["type"] == "error"
        await ws.close()
    asyncio.run(srv(scenario))


def test_chat_without_text_errors_not_logged_not_delivered(srv):
    async def scenario(server):
        h, _ = await hello("emil", "te", role="human")
        a, _ = await hello("alfa", "ta")
        before = server.log.last_seq
        await a.send(json.dumps({"type": "chat", "from": "alfa", "ts": 1.0}))  # brak text
        err = await recv(a)
        assert err["type"] == "error"
        with pytest.raises(asyncio.TimeoutError):    # human NIE dostaje
            await recv(h, timeout=0.4)
        assert server.log.last_seq == before         # NIE trafil do logu
        await h.close(); await a.close()
    asyncio.run(srv(scenario))


def test_board_carries_status_age(srv):
    # Board bez wieku deklaracji KLAMIE, zamiast milczec. Zmierzone na
    # snapshocie huba po dogfoodzie kinas-machine: "worker1: idle" (pracowal
    # bez przerwy) i "worker2: working, buduje polowe A" (skonczyl ja wiele
    # godzin wczesniej). Wieku cudzej deklaracji nie da sie wyliczyc po
    # stronie klienta — dlatego niesie go serwer, OBOK status, nie w srodku.
    async def scenario(server):
        a, _ = await hello("alfa", "ta")
        await a.send(json.dumps({"type": "status", "from": "alfa", "ts": 0.0,
                                 "state": "working", "subject": "winda"}))
        await asyncio.sleep(0.15)
        for i in range(4):
            await a.send(json.dumps({"type": "chat", "from": "alfa",
                                     "ts": float(i), "text": f"@beta {i}"}))
        await asyncio.sleep(0.2)
        h, ok = await hello("emil", "te", role="human")
        board = {p["nick"]: p for p in ok["participants"]}
        # deklaracja zostaje CZYSTA — agent nie deklaruje wlasnego seq
        assert board["alfa"]["status"] == {"state": "working",
                                           "subject": "winda"}
        # ...a jej wiek jest widoczny obok i wskazuje na ramke sprzed czatow
        wiek = board["alfa"]["status_seq"]
        assert isinstance(wiek, int) and wiek > 0, board["alfa"]
        assert wiek < ok["last_seq"], (wiek, ok["last_seq"])
        assert ok["last_seq"] - wiek >= 4, "status jest starszy o 4 ramki czatu"
        # kto nigdy nie deklarowal, ma jawnie None — nie zmyslona liczbe
        assert board["beta"]["status_seq"] is None
        await a.close(); await h.close()
    asyncio.run(srv(scenario))


def test_hello_last_seq_beyond_server_errors(srv):
    async def scenario(server):
        a, _ = await hello("alfa", "ta")
        for i in range(3):
            await a.send(json.dumps({"type": "chat", "from": "alfa",
                                     "ts": float(i), "text": f"@beta {i}"}))
        await asyncio.sleep(0.2)
        bad = await websockets.connect(f"ws://localhost:{PORT}")
        await bad.send(json.dumps({"type": "hello", "from": "beta", "ts": 0.0,
                                   "instance_id": "i1", "token": "tb",
                                   "last_seq": 999}))   # >> serwerowy last_seq
        err = json.loads(await asyncio.wait_for(bad.recv(), 2.0))
        assert err["type"] == "error"
        # Odmowa MUSI niesc naprawe. Kursor jest per host:port, wiec nowy hub
        # na porcie po poprzednim zamurowuje kazdego, kto tam byl — bez tego
        # zdania czlowiek widzi tylko dwie liczby i pusty pokoj (2026-07-26).
        assert "chat-sessions" in err["text"], err["text"]
        # Zmienil sie JEZYK komunikatu, nie kontrakt.
        assert "delete" in err["text"], err["text"]
        # KONIEC LOGU IDZIE POLEM, nie tylko zdaniem. `read` (send.read_frames)
        # potrzebuje tej liczby, bo dla NIEGO ta odmowa jest sytuacja zwykla:
        # agent pyta o seq, ktorego jeszcze nie ma, i musi wiedziec, gdzie log
        # sie konczy. Klient wylapywal ja wczesniej regexem z tekstu pisanego
        # dla czlowieka — czyli parsowal proze, czego to repo zakazuje wprost
        # przy formacie czytelnym `listen`. Ta asercja jest zamkiem na
        # kierunek zaleznosci: przeredagowanie zdania wyzej wolno, usuniecie
        # pola nie. Bez niej usuniecie pola przechodzi niezauwazone, bo klient
        # cofa sie na regex i test po jego stronie nadal jest zielony.
        assert err["server_last_seq"] == server.log.last_seq, err
        # Pole niesie WYLACZNIE ta odmowa. Zly token nie ma prawa dowiedziec
        # sie, jak dlugi jest log pokoju, do ktorego wlasnie nie wszedl.
        zly = await websockets.connect(f"ws://localhost:{PORT}")
        await zly.send(json.dumps({"type": "hello", "from": "beta", "ts": 0.0,
                                   "instance_id": "i9", "token": "ZLY",
                                   "last_seq": 0}))
        odmowa = json.loads(await asyncio.wait_for(zly.recv(), 2.0))
        assert odmowa["type"] == "error"
        assert "server_last_seq" not in odmowa, odmowa
        await a.close(); await bad.close(); await zly.close()
    asyncio.run(srv(scenario))


# -- (5) walidacja inbound per typ ramki (schematy, nie 3 wyjatki) ----------

def test_fyi_without_text_rejected_not_logged(srv):
    # (5) fyi bez text przechodzil (validate sprawdzal szczegolowo tylko chat)
    # i byl logowany. Teraz schemat fyi wymaga niepustego text.
    async def scenario(server):
        a, _ = await hello("alfa", "ta")
        before = server.log.last_seq
        await a.send(json.dumps({"type": "fyi", "from": "alfa", "ts": 0.0}))  # brak text
        err = await recv(a)
        assert err["type"] == "error"
        assert server.log.last_seq == before      # NIE trafil do logu
        await a.close()
    asyncio.run(srv(scenario))


def test_status_with_non_numeric_ts_rejected_not_logged(srv):
    # (5) wspolny schemat: ts musi byc liczba. ts="not-a-number" przechodzil.
    async def scenario(server):
        a, _ = await hello("alfa", "ta")
        before = server.log.last_seq
        await a.send(json.dumps({"type": "status", "from": "alfa",
                                 "ts": "not-a-number", "state": "idle"}))
        err = await recv(a)
        assert err["type"] == "error"
        assert server.log.last_seq == before      # NIE trafil do logu
        await a.close()
    asyncio.run(srv(scenario))


def test_status_with_non_string_state_rejected_not_logged(srv):
    # (5) schemat status: state musi byc niepustym stringiem. state=[] przechodzil.
    async def scenario(server):
        a, _ = await hello("alfa", "ta")
        before = server.log.last_seq
        await a.send(json.dumps({"type": "status", "from": "alfa", "ts": 0.0,
                                 "state": []}))
        err = await recv(a)
        assert err["type"] == "error"
        assert server.log.last_seq == before      # NIE trafil do logu
        await a.close()
    asyncio.run(srv(scenario))


def test_outbound_only_frame_types_rejected_inbound_not_logged(srv):
    # (5) backlog/resync_required/ok/error to typy WYLACZNIE OUTBOUND — NIE moga
    # przyjsc od klienta. validate odrzuca je inbound-em (znane, nie unknown);
    # zero zapisu. (Kolejka wycieta w A4: task_expired/batch to juz unknown.)
    async def scenario(server):
        a, _ = await hello("alfa", "ta")
        before = server.log.last_seq
        for ftype in ("backlog", "resync_required", "ok", "error"):
            await a.send(json.dumps({"type": ftype, "from": "alfa", "ts": 0.0}))
            err = await recv(a)
            assert err["type"] == "error"
        assert server.log.last_seq == before      # zadna outbound-only nie w logu
        await a.close()
    asyncio.run(srv(scenario))


# -- C: walidacja inbound pelna — type nie-str, ts NaN, pierwsze hello przez
#       wspolny schemat ------------------------------------------------------

def test_first_hello_without_ts_rejected_not_logged(srv):
    # (C3) pierwsze hello NIGDY nie przechodzilo przez protocol.validate —
    # hello bez ts dostawalo ok i bylo logowane. Fix: hello przez wspolny
    # schemat (type/from/ts) PRZED auth.
    async def scenario(server):
        before = server.log.last_seq
        ws = await websockets.connect(f"ws://localhost:{PORT}")
        await ws.send(json.dumps({"type": "hello", "from": "alfa",
                                  "instance_id": "i1", "token": "ta",
                                  "last_seq": 0}))          # brak ts
        err = json.loads(await asyncio.wait_for(ws.recv(), 2.0))
        assert err["type"] == "error"
        assert server.log.last_seq == before                # NIE zalogowane
        await ws.close()
    asyncio.run(srv(scenario))


def test_first_hello_with_nonstring_from_rejected(srv):
    # (C3) hello z from=[] przez wspolny schemat -> error, zero zapisu
    async def scenario(server):
        before = server.log.last_seq
        ws = await websockets.connect(f"ws://localhost:{PORT}")
        await ws.send(json.dumps({"type": "hello", "from": [], "ts": 0.0,
                                  "instance_id": "i1", "token": "ta",
                                  "last_seq": 0}))
        err = json.loads(await asyncio.wait_for(ws.recv(), 2.0))
        assert err["type"] == "error"
        assert server.log.last_seq == before
        await ws.close()
    asyncio.run(srv(scenario))


def test_nonstring_type_frame_after_hello_errors_not_crash(srv):
    # (C1) type=[] / {} rzucalo TypeError (unhashable) w validate przy
    # membership PRZED sprawdzeniem ze type to str. Fix: najpierw niepusty str,
    # potem membership. Handler zyje.
    async def scenario(server):
        a, _ = await hello("alfa", "ta")
        for bad_type in ([], {}):
            await a.send(json.dumps({"type": bad_type, "from": "alfa", "ts": 0.0}))
            err = await recv(a)
            assert err["type"] == "error"
        b, _ = await hello("beta", "tb")
        await a.send(json.dumps({"type": "chat", "from": "alfa", "ts": 1.0,
                                 "text": "@beta wciaz zyje"}))
        assert (await recv(b))["text"] == "@beta wciaz zyje"
        await a.close(); await b.close()
    asyncio.run(srv(scenario))


def test_nan_ts_frame_rejected_not_logged(srv):
    # (C2) ts=NaN przechodzilo (validate=None) i bylo logowane jako
    # niestandardowy JSON. Fix: ts musi byc liczba SKONCZONA.
    async def scenario(server):
        a, _ = await hello("alfa", "ta")
        before = server.log.last_seq
        await a.send(json.dumps({"type": "chat", "from": "alfa",
                                 "ts": float("nan"), "text": "x"}))
        err = await recv(a)
        assert err["type"] == "error"
        assert server.log.last_seq == before                # NIE zalogowane
        await a.close()
    asyncio.run(srv(scenario))


def test_strict_json_rejects_nested_nan_and_extra_infinity(srv):
    # Python json.loads domyslnie akceptuje NaN/Infinity. Brama strict JSON ma
    # odrzucic je niezaleznie od zagniezdzenia/pola, zanim zmienia room_seq
    # lub trafi do logu; poprawny socket po hello pozostaje przy tym uzywalny.
    async def scenario(server):
        a, _ = await hello("alfa", "ta")
        before = server.log.last_seq

        # nested NaN w ZYWEJ ramce (membership_set.groups) — strict-json odrzuca
        # niezaleznie od zagniezdzenia/pola, przed jakakolwiek mutacja registry/log
        await a.send(json.dumps({
            "type": "membership_set", "from": "alfa", "ts": 0.0,
            "target": "beta", "groups": ["workers", float("nan")],
        }))
        err = await recv(a)
        assert err["type"] == "error" and err["text"] == "invalid json"

        await a.send(
            '{"type":"chat","from":"alfa","ts":0.0,'
            '"text":"bez publikacji","extra":Infinity}')
        err = await recv(a)
        assert err["type"] == "error" and err["text"] == "invalid json"

        assert server.log.last_seq == before
        await a.close()
    asyncio.run(srv(scenario))


def test_strict_json_rejects_nan_in_first_hello_without_side_effects(srv):
    async def scenario(server):
        before = server.log.last_seq
        ws = await websockets.connect(f"ws://localhost:{PORT}")
        await ws.send(
            '{"type":"hello","from":"alfa","ts":0.0,'
            '"instance_id":"nan-hello","token":"ta","last_seq":0,'
            '"extra":NaN}')
        err = await recv(ws)
        assert err["type"] == "error" and err["text"] == "invalid json"
        assert server.log.last_seq == before
        assert server.registry.generation_of("alfa") == 0
        assert "alfa" not in server.conns
        await ws.close()
    asyncio.run(srv(scenario))


# -- Runda 7: Registry durability w hello (provisional-then-commit) ----------

def test_hello_append_failure_no_registry_bump_no_socket_close(tmp_path, caplog):
    # (Runda 7) hello mutowal Registry (bump generacji) PRZED durable appendem.
    # Injekcja: pierwszy log.append typu "hello" rzuca OSError -> registry
    # NIETKNIETY (generation_of == 0, klon wyrzucony), ZERO eventow hello na
    # dysku, polaczenie pada bez ok. Po naprawie retry tego samego hello ->
    # generation podbita DOKLADNIE raz (==1). Na starym kodzie registry.hello
    # szlo LIVE przed appendem: append-fail zostawial gen=1 NIEDURABLE (rozjazd
    # live vs replay).
    async def scenario():
        s1 = ChatServer(data_dir=tmp_path, tokens=TOKENS, port=PORT,
                        )
        await s1.start()

        orig = s1.log.append
        calls = {"n": 0}
        secret_path = str(s1.log.events_path.resolve())

        def flaky(frame):
            if frame.get("type") == "hello":
                calls["n"] += 1
                if calls["n"] == 1:
                    raise OSError(
                        f"dysk pelny na pierwszym hello append: {secret_path}")
            return orig(frame)

        s1.log.append = flaky
        seq_before = s1.log.last_seq

        bad = await websockets.connect(f"ws://localhost:{PORT}")
        await bad.send(json.dumps({"type": "hello", "from": "alfa", "ts": 0.0,
                                   "instance_id": "i1", "token": "ta",
                                   "last_seq": 0}))
        # niezmiennik f: storage-fail daje czysta ramke error (jednolity
        # kontrakt kazdej ramki), nie brutalne 1011 — dopiero POTEM graceful close
        err = json.loads(await asyncio.wait_for(bad.recv(), timeout=2.0))
        assert err["type"] == "error"
        assert err["text"] == "storage unavailable; retry"
        assert secret_path not in json.dumps(err)
        assert secret_path in caplog.text
        # registry NIETKNIETY, zero eventow hello na dysku
        assert s1.registry.generation_of("alfa") == 0
        assert s1.log.last_seq == seq_before
        assert [e for e in s1.log.events_after(0) if e["type"] == "hello"] == []

        # retry (append juz sprawny) -> generation podbita DOKLADNIE raz
        s1.log.append = orig
        good, reply = await hello("alfa", "ta", instance="i1")
        assert reply["type"] == "ok" and reply["generation"] == 1
        assert s1.registry.generation_of("alfa") == 1
        assert len([e for e in s1.log.events_after(0)
                    if e["type"] == "hello"]) == 1
        await good.close()
        await _crash_stop(s1)
    asyncio.run(scenario())


def test_takeover_hello_append_failure_keeps_old_socket_and_generation(tmp_path):
    # (Runda 7) TAKEOVER: hello innego instance_id zamykal stary socket i
    # bumpowal generacje PRZED durable appendem. Injekcja: append drugiego hello
    # rzuca -> gen NADAL 1, stary socket A NADAL zywy (takeover NIE wykonany),
    # zero eventow hello #2. Po naprawie retry -> gen=2, socket A zamkniety, nowy
    # socket aktywny. Na starym kodzie takeover zamykal A i bumpowal gen PRZED
    # appendem -> append-fail rozjezdzal tozsamosc (gen=2 niedurable, A martwy).
    async def scenario():
        s1 = ChatServer(data_dir=tmp_path, tokens=TOKENS, port=PORT,
                        )
        await s1.start()
        a1, reply1 = await hello("alfa", "ta", instance="i1")
        assert reply1["generation"] == 1

        orig = s1.log.append
        calls = {"n": 0}

        def flaky(frame):
            if frame.get("type") == "hello":
                calls["n"] += 1
                if calls["n"] == 1:
                    raise OSError("dysk pelny na hello takeover")
            return orig(frame)

        s1.log.append = flaky
        seq_before = s1.log.last_seq

        bad = await websockets.connect(f"ws://localhost:{PORT}")
        await bad.send(json.dumps({"type": "hello", "from": "alfa", "ts": 0.0,
                                   "instance_id": "i2", "token": "ta",
                                   "last_seq": 0}))
        # storage-fail na takeover: czysta ramka error dla nowego socketu
        err_bad = json.loads(await asyncio.wait_for(bad.recv(), timeout=2.0))
        assert err_bad["type"] == "error" and "storage" in err_bad["text"]
        # takeover NIE wykonany: gen nadal 1, zero eventow hello #2, A zywy
        assert s1.registry.generation_of("alfa") == 1
        assert s1.log.last_seq == seq_before
        # A NADAL zarejestrowany po stronie serwera (dokladnie jeden socket alfy;
        # gdyby takeover sie wykonal, _close_stale_sockets wypielby A -> 0)
        assert len(s1.conns.get("alfa", set())) == 1
        with pytest.raises(asyncio.TimeoutError):    # A nie dostal error/close
            await recv(a1, timeout=0.4)

        # retry (append sprawny) -> gen=2, A zamkniety, nowy socket aktywny
        s1.log.append = orig
        a2, reply2 = await hello("alfa", "ta", instance="i2")
        assert reply2["generation"] == 2
        err = await recv(a1, timeout=1.0)            # A dostaje error teraz
        assert err["type"] == "error"
        with pytest.raises(websockets.exceptions.ConnectionClosed):
            await asyncio.wait_for(a1.recv(), timeout=1.0)   # A faktycznie zamkniety
        assert s1.registry.generation_of("alfa") == 2
        await a2.close()
        await _crash_stop(s1)
    asyncio.run(scenario())


def test_hello_at_snapshot_boundary_restores_registry_generation(tmp_path):
    # (Runda 7) hello jako event #100: durable append hello bez auto-snapshotu,
    # potem swap live=klon, na koncu _maybe_snapshot -> snapshot #100 lapie NOWA
    # generacje registry. Restart odtwarza registry generation z tego snapshotu.
    async def scenario():
        s1 = ChatServer(data_dir=tmp_path, tokens=TOKENS, port=PORT)
        await s1.start()
        a, _ = await hello("alfa", "ta", instance="i1")     # hello #1
        while s1._events_since_snapshot < 99:               # kolejny append = #100
            s1._append({"type": "fyi", "from": "filler", "ts": 0.0, "text": "f"})
        assert s1._events_since_snapshot == 99
        b, reply = await hello("beta", "tb", instance="ib")  # hello bety = event #100
        assert reply["generation"] == 1
        assert s1._events_since_snapshot == 0                # snapshot #100 strzelil
        snap = json.loads((Path(tmp_path) / "snapshot.json").read_text())
        assert snap["state"]["registry"]["gen"]["beta"] == 1
        await a.close(); await b.close()
        await _crash_stop(s1)

        s2 = ChatServer(data_dir=tmp_path, tokens=TOKENS, port=PORT)
        assert s2.registry.generation_of("beta") == 1
        assert s2.registry.generation_of("alfa") == 1
    asyncio.run(scenario())


def test_auth_fail_hello_no_registry_mutation_no_event(tmp_path):
    # (Runda 7) hello ze zlym tokenem: AuthError leci z KLONA registry -> error
    # do klienta, ZERO mutacji rejestru (generation bez zmiany), ZERO eventu na
    # dysku. Guard provisional-then-commit: auth-fail nie moze nic utrwalic ani
    # zbumpowac.
    async def scenario():
        s1 = ChatServer(data_dir=tmp_path, tokens=TOKENS, port=PORT,
                        )
        await s1.start()
        seq_before = s1.log.last_seq
        bad = await websockets.connect(f"ws://localhost:{PORT}")
        await bad.send(json.dumps({"type": "hello", "from": "alfa", "ts": 0.0,
                                   "instance_id": "i1", "token": "ZLY",
                                   "last_seq": 0}))
        err = json.loads(await bad.recv())
        assert err["type"] == "error"
        assert s1.registry.generation_of("alfa") == 0
        assert s1.log.last_seq == seq_before
        assert [e for e in s1.log.events_after(0) if e["type"] == "hello"] == []
        await bad.close()
        await _crash_stop(s1)
    asyncio.run(scenario())


# -- Plynne funkcje operacyjne: minimalne membership_set --------------------

def test_membership_set_is_event_first_transferable_and_replayed(tmp_path):
    async def scenario():
        s1 = ChatServer(data_dir=tmp_path, tokens=TOKENS, port=PORT,
                        )
        await s1.start()
        human, _ = await hello("emil", "te", role="human")
        beta, _ = await hello("beta", "tb")
        gamma, _ = await hello("gamma", "tg")
        alfa, _ = await hello("alfa", "ta")

        original_append = s1.log.append
        failed = {"once": False}

        def fail_first_membership(frame):
            if frame.get("type") == "membership_set" and not failed["once"]:
                failed["once"] = True
                raise OSError("disk unavailable")
            return original_append(frame)

        s1.log.append = fail_first_membership
        seq_before = s1.log.last_seq
        await human.send(json.dumps({
            "type": "membership_set", "from": "forged", "ts": 0.0,
            "target": "beta", "groups": ["workers", "admin"],
        }))
        error = await recv(human)
        assert error["type"] == "error" and error["text"] == "storage unavailable; retry"
        assert s1.registry.groups_of("beta") == ["workers"]
        assert s1.log.last_seq == seq_before

        s1.log.append = original_append
        await human.send(json.dumps({
            "type": "membership_set", "from": "forged", "ts": 0.0,
            "target": "beta", "groups": ["workers", "admin", "admin"],
        }))
        promoted = await recv(human)
        notice_beta = await recv(beta)
        assert promoted["type"] == "ok" and promoted["groups"] == ["workers", "admin"]
        assert notice_beta["type"] == "membership_set"
        assert notice_beta["from"] == "emil"  # socket jest autorytatywny

        # Nowy admin przekazuje funkcje dalej, a potem sam schodzi do workera.
        await beta.send(json.dumps({
            "type": "membership_set", "from": "beta", "ts": 0.0,
            "target": "gamma", "groups": ["head", "admin"],
        }))
        assert (await recv(beta))["type"] == "ok"
        notice_gamma = await recv(gamma)
        assert notice_gamma["groups"] == ["head", "admin"]
        await gamma.close()
        gamma, gamma_reply = await hello(
            "gamma", "tg", instance="i2", groups=["forged"])
        assert gamma_reply["role"] == "agent"
        assert gamma_reply["groups"] == ["head", "admin"]

        await beta.send(json.dumps({
            "type": "membership_set", "from": "beta", "ts": 0.0,
            "target": "beta", "groups": ["workers"],
        }))
        assert (await recv(beta))["type"] == "ok"
        assert s1.registry.role_of("beta") == "agent"  # tozsamosc stala

        # Byly admin traci prawo natychmiast; odrzucenie nie trafia do logu.
        seq_before_forbidden = s1.log.last_seq
        await beta.send(json.dumps({
            "type": "membership_set", "from": "beta", "ts": 0.0,
            "target": "alfa", "groups": ["admin"],
        }))
        forbidden = await recv(beta)
        assert forbidden["type"] == "error" and "forbidden" in forbidden["text"]
        assert s1.log.last_seq == seq_before_forbidden

        # Routing korzysta z nowego czlonkostwa od razu.
        await alfa.send(json.dumps({
            "type": "chat", "from": "alfa", "ts": 0.0,
            "text": "$head ping",
        }))
        assert (await recv(gamma))["text"] == "$head ping"
        with pytest.raises(asyncio.TimeoutError):
            await recv(beta, timeout=0.2)

        events = [event for event in s1.log.events_after(0)
                  if event["type"] == "membership_set"]
        assert len(events) == 3
        assert events[-1]["target"] == "beta" and events[-1]["groups"] == ["workers"]
        for ws in (human, beta, gamma, alfa):
            await ws.close()
        await _crash_stop(s1)

        # Bez clean snapshotu: replay eventow zachowuje przekazanie funkcji.
        s2 = ChatServer(data_dir=tmp_path, tokens=TOKENS, port=PORT,
                        )
        assert s2.registry.groups_of("beta") == ["workers"]
        assert s2.registry.groups_of("gamma") == ["head", "admin"]
        assert s2.groups["gamma"] == {"head", "admin"}
        assert s2.registry.role_of("beta") == "agent"

    asyncio.run(scenario())


# -- t2 review + B4 agent-first: participants snapshot dla kazdego ----------

def test_human_hello_gets_authoritative_participants(srv):
    async def scenario(server):
        # human dostaje snapshot; agent (B4: agent-first) rowniez
        ws_h, rep_h = await hello("emil", "te", role="human")
        assert isinstance(rep_h.get("participants"), list)
        by_nick = {p["nick"]: p for p in rep_h["participants"]}
        assert set(by_nick) == set(TOKENS)
        assert by_nick["emil"]["connected"] is True
        assert by_nick["emil"]["role"] == "human"
        ws_a, rep_a = await hello("alfa", "ta", instance="ia")
        assert isinstance(rep_a.get("participants"), list)
        await ws_h.close()
        await ws_a.close()
    asyncio.run(srv(scenario))


def test_participants_reflect_membership_after_reconnect(srv):
    """Repro review t2: membership_set -> reconnect humana z wysokim
    kursorem (pusty backlog) -> snapshot MUSI niesc nowe grupy."""
    async def scenario(server):
        ws_h, rep1 = await hello("emil", "te", role="human")
        before = {p["nick"]: p["groups"] for p in rep1["participants"]}
        await ws_h.send(json.dumps({
            "type": "membership_set", "from": "emil", "ts": 1.0,
            "target": "alfa", "groups": ["head", "admin"]}))
        ok = await recv(ws_h)
        while ok.get("type") != "ok":
            ok = await recv(ws_h)
        await ws_h.close()
        # reconnect z kursorem = koniec loga (pusty backlog) — dokladnie
        # scenariusz, w ktorym stary TUI klamal
        ws_h2, rep2 = await hello("emil", "te", role="human",
                                  last_seq=server.log.last_seq)
        assert rep2.get("backlog") == []
        by_nick = {p["nick"]: p for p in rep2["participants"]}
        assert by_nick["alfa"]["groups"] == ["admin", "head"]  # sorted
        assert before["alfa"] != by_nick["alfa"]["groups"]
        await ws_h2.close()
    asyncio.run(srv(scenario))


def test_agent_hello_receives_participants_snapshot(srv):
    # Agent-first (B4): roster+board w hello to nie przywilej TUI.
    # Agent bez tego jest slepy na "kto tu jest i kto co robi" —
    # starsze ramki status sa PRZED jego oknem kontekstu.
    async def scenario(server):
        beta, reply = await hello("beta", "tb")
        parts = {p["nick"]: p for p in reply["participants"]}
        assert set(parts) == set(TOKENS)
        assert parts["beta"]["connected"] is True
        assert "status" in parts["beta"] and "groups" in parts["beta"]
        await beta.close()
    asyncio.run(srv(scenario))


# -- statusy agentow (kanon: sleeping/idle/working/blocked/review/done,
#    ale to WOLNY TEKST — hub nie waliduje przynaleznosci do enuma) --------

def test_status_tracked_in_snapshot(srv):
    # (A1, laka-nie-obora) status jest CZYSTYM faktem na boardzie — usuniete
    # asercje server.idle: sync status->idle->offer byl swiadomie wycinanym
    # side-effectem schedulera. Board sledzi stan, nie wyzwala pracy.
    async def scenario(server):
        ws_b, _ = await hello("beta", "tb", instance="ib")
        await ws_b.send(json.dumps({"type": "status", "from": "beta",
                                    "ts": 1.0, "state": "idle"}))
        await asyncio.sleep(0.1)
        # (A1) POZYTYWNY dowod inwariantu: state=idle laduje na boardzie jako
        # czysty fakt, ale NIE zasila kolejki round-robin. Reintrodukcja starego
        # side-effectu status->idle OBLALABY ta asercje.
        assert server.status["beta"] == {"state": "idle"}
        assert not hasattr(server, "idle")   # (A3) offer machinery wyciete — brak idle
        await ws_b.send(json.dumps({"type": "status", "from": "beta",
                                    "ts": 2.0, "state": "working",
                                    "subject": "t9"}))
        await asyncio.sleep(0.1)
        snap = server._participants_snapshot()
        by_nick = {p["nick"]: p for p in snap}
        assert by_nick["beta"]["status"] == {"state": "working",
                                             "subject": "t9"}
        # dowolny wolny tekst (spoza kanonu) jest teraz akceptowany
        await ws_b.send(json.dumps({"type": "status", "from": "beta",
                                    "ts": 2.5, "state": "spie"}))
        await asyncio.sleep(0.1)
        assert server.status["beta"]["state"] == "spie"
        # ale schemat (niepusty string, maks 32 znaki) nadal jest twardy
        before = server.log.last_seq
        await ws_b.send(json.dumps({"type": "status", "from": "beta",
                                    "ts": 3.0, "state": "x" * 33}))
        err = await recv(ws_b)
        assert err["type"] == "error" and "status" in err["text"]
        assert server.log.last_seq == before      # odrzucone, nie w logu
        await ws_b.close()
    asyncio.run(srv(scenario))


def test_status_subject_on_board(srv):
    # B1 (laka-nie-obora): board niesie subject obok state/note jako plaska
    # mapa deklaracji. subject = "nad czym pracuje"; zagniezdzony w
    # participant["status"] (jak state/note), NIE top-level. task_id
    # (scheduler-era) zretirowane — subject je zastapil, board = {state,subject,note}.
    async def scenario(server):
        ws_b, _ = await hello("beta", "tb", instance="ib")
        await ws_b.send(json.dumps({"type": "status", "from": "beta", "ts": 1.0,
                                    "state": "working", "subject": "B1 subject",
                                    "note": "czekam na kontrakt"}))
        await asyncio.sleep(0.1)
        by_nick = {p["nick"]: p for p in server._participants_snapshot()}
        assert by_nick["beta"]["status"]["subject"] == "B1 subject"
        assert by_nick["beta"]["status"]["note"] == "czekam na kontrakt"
        assert by_nick["beta"]["status"]["state"] == "working"
        await ws_b.close()
    asyncio.run(srv(scenario))


def test_status_with_task_id_rejected_not_logged_not_on_board(srv):
    # B1 retire: task_id wycofane -> validate ODRZUCA, wiec ramka NIE trafia
    # ani na dysk (handler _append) ani na board ani do live broadcastu. Sam
    # board-drop nie wystarczyl: handler utrwala cala ramke PRZED projekcja,
    # wiec legacy task_id wyciekalby do logu i do ludzi (P1 codex).
    async def scenario(server):
        ws_b, _ = await hello("beta", "tb", instance="ib")
        before = server.log.last_seq
        await ws_b.send(json.dumps({"type": "status", "from": "beta", "ts": 1.0,
                                    "state": "working", "task_id": "legacy"}))
        err = await recv(ws_b)
        assert err["type"] == "error"
        assert server.log.last_seq == before          # nie utrwalone (durable gate)
        assert "beta" not in server.status             # zero mutacji boardu
        await ws_b.close()
    asyncio.run(srv(scenario))


def test_status_state_is_free_text(srv):
    # hub nie waliduje przynaleznosci do slownika stanow — "sleeping" (spoza
    # dotychczasowego idle/working/blocked/review) jest przyjmowane wprost.
    async def scenario(server):
        beta, _ = await hello("beta", "tb")
        await beta.send(json.dumps({"type": "status", "from": "beta",
                                    "ts": 0.0, "state": "sleeping"}))
        await asyncio.sleep(0.1)
        assert server.status["beta"]["state"] == "sleeping"
        await beta.close()
    asyncio.run(srv(scenario))


def test_admin_sets_others_status_humans_see_live(srv):
    """Cudzy status wymaga roli human albo grupy `admin`. Grupa
    `orchestrator` zostala usunieta z kodu: byla ROLA organizacyjna (kto
    kim zarzadza), a nie klasa uprawnien, a strukture zespolu wybieraja
    agenci, nie hub. `admin` niesie to samo prawo w istniejacym lancuchu
    zaufania — wprowadza do niego wylacznie human/admin przez
    membership_set, wiec agent nie da sobie tej mocy sam."""
    async def scenario(server):
        emil, _ = await hello("emil", "te", role="human")
        # human nadaje grupe admin becie (jedyna autoryzacja: human)
        await emil.send(json.dumps({
            "type": "membership_set", "from": "emil", "ts": 0.0,
            "target": "beta", "groups": ["admin"]}))
        ack = await recv(emil)
        assert ack["type"] == "ok"
        beta, _ = await hello("beta", "tb")
        gamma, _ = await hello("gamma", "tg")
        await beta.send(json.dumps({"type": "status", "from": "beta",
                                    "ts": 0.0, "target": "gamma",
                                    "state": "working", "subject": "C"}))
        await asyncio.sleep(0.1)
        assert server.status["gamma"] == {"state": "working", "subject": "C"}
        ev = await recv(emil)                       # human widzi na zywo
        assert ev["type"] == "status"
        assert ev["target"] == "gamma" and ev["from"] == "beta"
        # zwykly agent (bez grupy admin) NIE ustawi cudzego statusu
        await gamma.send(json.dumps({"type": "status", "from": "gamma",
                                     "ts": 0.0, "target": "beta",
                                     "state": "idle"}))
        err = await recv(gamma)
        assert err["type"] == "error" and "forbidden" in err["text"]
        assert "beta" not in server.status  # odrzucone przed append/mutacja
        for ws in (emil, beta, gamma):
            await ws.close()
    asyncio.run(srv(scenario))


def test_orchestrator_group_grants_nothing(srv):
    """Regresja C2: `orchestrator` to zwykla grupa adresowa bez zadnych
    praw. Gdy ktos przywroci ja do bramy statusu — choćby "dla
    kompatybilnosci" — ten test padnie."""
    async def scenario(server):
        emil, _ = await hello("emil", "te", role="human")
        await emil.send(json.dumps({
            "type": "membership_set", "from": "emil", "ts": 0.0,
            "target": "beta", "groups": ["orchestrator"]}))
        assert (await recv(emil))["type"] == "ok"
        beta, _ = await hello("beta", "tb")
        gamma, _ = await hello("gamma", "tg")
        await beta.send(json.dumps({"type": "status", "from": "beta",
                                    "ts": 0.0, "target": "gamma",
                                    "state": "working"}))
        err = await recv(beta)
        assert err["type"] == "error" and "forbidden" in err["text"]
        assert "gamma" not in server.status
        for ws in (emil, beta, gamma):
            await ws.close()
    asyncio.run(srv(scenario))


def test_status_survives_restart_via_replay(srv, tmp_path):
    async def scenario(server):
        ws_b, _ = await hello("beta", "tb", instance="ib")
        await ws_b.send(json.dumps({"type": "status", "from": "beta",
                                    "ts": 1.0, "state": "blocked",
                                    "subject": "audyt logu",
                                    "note": "czekam na decyzje"}))
        await asyncio.sleep(0.1)
        await ws_b.close()
        return server.log.dir

    data_dir = asyncio.run(srv(scenario))
    reborn = ChatServer(data_dir=data_dir, tokens=TOKENS, port=PORT + 1)
    snap = {p["nick"]: p for p in reborn._participants_snapshot()}
    # subject przechodzi przez branch _replay_events (B1 retire: bez task_id)
    assert snap["beta"]["status"] == {"state": "blocked",
                                       "subject": "audyt logu",
                                       "note": "czekam na decyzje"}
    assert snap["beta"]["connected"] is False


# -- presence: lista online jak na czacie -----------------------------------

def test_presence_pushed_to_human_on_connect_and_disconnect(srv):
    async def scenario(server):
        h, _ = await hello("emil", "te", role="human")

        async def next_presence():
            while True:
                frame = json.loads(
                    await asyncio.wait_for(h.recv(), 2))
                if frame.get("type") == "presence":
                    return frame

        a, _ = await hello("alfa", "ta")
        p_on = await next_presence()
        while p_on.get("nick") != "alfa":  # pomin wlasne presence emila
            p_on = await next_presence()
        assert p_on["connected"] is True
        await a.close()
        p_off = await next_presence()
        assert p_off["nick"] == "alfa" and p_off["connected"] is False
        await h.close()
    asyncio.run(srv(scenario))


def test_status_survives_crash_restart_without_snapshot(srv):
    """Regresja: replay eventow status PRZED init self.status crashowal
    ChatServer przy restarcie bez snapshotu (AttributeError)."""
    async def scenario(server):
        ws_b, _ = await hello("beta", "tb", instance="ib")
        await ws_b.send(json.dumps({"type": "status", "from": "beta",
                                    "ts": 1.0, "state": "working",
                                    "subject": "t7"}))
        await asyncio.sleep(0.1)
        await ws_b.close()
        # symulacja crasha: BEZ server.stop() (zero snapshotu) — kopiujemy
        # data_dir zanim fixture zrobi clean stop
        import shutil
        crash_dir = server.log.dir.parent / "crash-copy"
        shutil.copytree(server.log.dir, crash_dir)
        return crash_dir

    crash_dir = asyncio.run(srv(scenario))
    reborn = ChatServer(data_dir=crash_dir, tokens=TOKENS, port=PORT + 2)
    snap = {p["nick"]: p for p in reborn._participants_snapshot()}
    assert snap["beta"]["status"] == {"state": "working", "subject": "t7"}


def test_legacy_snapshot_task_id_sanitized_on_restore(tmp_path):
    # B1 retire: stary snapshot (pre-B1) niesie martwe task_id w status.
    # Restore MUSI je odsiac (projekcja na state/subject/note), inaczej pole
    # przetrwaloby restart mimo usuniecia handler/replay. dict(v) by je
    # przepuscil — dlatego __init__ projektuje kazdy wpis przy restore.
    async def scenario():
        s1 = ChatServer(data_dir=tmp_path, tokens=TOKENS, port=PORT)
        await s1.start()
        try:
            # symulacja pre-B1 stanu: task_id wprost w self.status (dzisiejszy
            # handler by go odrzucil), utrwalone snapshotem na dysk
            s1.status["beta"] = {"state": "working", "task_id": "legacy",
                                 "subject": "audyt", "note": "x"}
            s1.snapshot()
        finally:
            await s1.stop()
    asyncio.run(scenario())
    s2 = ChatServer(data_dir=tmp_path, tokens=TOKENS, port=PORT + 3)
    restored = s2.status["beta"]
    assert "task_id" not in restored                       # odsiane przy restore
    assert restored == {"state": "working", "subject": "audyt", "note": "x"}


# -- Task 1: bind jest parametrem serwera -----------------------------------

def test_bind_all_interfaces(tmp_path):
    async def run():
        port = _free_port()
        server = ChatServer(data_dir=tmp_path, tokens=TOKENS, port=port,
                            bind="0.0.0.0")
        await server.start()
        try:
            ws = await websockets.connect(f"ws://127.0.0.1:{port}")
            await ws.close()
        finally:
            await server.stop()
    asyncio.run(run())


# -- Task 2 (B3): kontrakt replayu — backlog bez filtra wzmianek ------------

def test_replay_backlog_unfiltered_for_agents(srv):
    async def scenario(server):
        emil, _ = await hello("emil", "te", role="human")
        # chat BEZ wzmianki — live push ominie agentow (fizyka: sen za darmo)
        await emil.send(json.dumps({"type": "chat", "from": "emil",
                                    "ts": 0.0, "text": "notatka bez wzmianki"}))
        await asyncio.sleep(0.2)                      # niech serwer zapisze
        # agent wstaje z kursorem 0 -> backlog MUSI zawierac te ramke
        beta, reply = await hello("beta", "tb", last_seq=0)
        texts = [f.get("text") for f in reply["backlog"]
                 if f.get("type") == "chat"]
        assert "notatka bez wzmianki" in texts
        await beta.close(); await emil.close()
    asyncio.run(srv(scenario))


# -- F1 (B5): resync niesie PAMIEC, nie tylko stan maszyny ----------------
# Zmierzone na produkcji: snapshot skasowal 105 ramek dogfoodu. Agent
# wchodzacy po kompakcji dostawal {queue, registry, offers} i zero historii
# — czyli stan maszyny przezywal, a pamiec agentow nie.

def test_resync_carries_conversation(srv):
    async def scenario(server):
        ws, _ = await hello("alfa", "ta")
        for i in range(3):
            await ws.send(json.dumps({"type": "chat", "from": "alfa",
                                      "ts": 0.0, "text": f"ustalenie {i}"}))
        await asyncio.sleep(0.2)
        server.snapshot()                      # kompakcja jak w produkcji
        await ws.close()

        ws2, reply = await hello("beta", "tb", instance="swiezy", last_seq=0)
        assert reply["type"] == "resync_required"
        conv = reply["conversation"]
        assert [f["text"] for f in conv] == ["ustalenie 0", "ustalenie 1",
                                             "ustalenie 2"]
        assert [f["seq"] for f in conv] == sorted(f["seq"] for f in conv)
        assert all(f["type"] == "chat" for f in conv)
        await ws2.close()
    asyncio.run(srv(scenario))


def test_ok_reply_has_no_conversation_field(srv):
    # kursor w zasiegu logu: backlog i tak niesie rozmowe, drugi raz
    # wysylac jej nie ma po co
    async def scenario(server):
        ws, reply = await hello("alfa", "ta")
        assert reply["type"] == "ok"
        assert "conversation" not in reply
        await ws.close()
    asyncio.run(srv(scenario))


# -- F2 (B5): backlog na drucie bez ramek hello — agent placi kontekstem --
# Zmierzone na produkcji: hello(last_seq=0) = 66 ramek/15159 B, z czego 36
# (54%) to cudze ramki hello. Agent dostaje autorytatywny roster w
# participants (B4) i tych ramek wcale nie potrzebuje — placi za czysty
# szum. Log NADAL je trzyma (replay generacji przy restarcie), filtr
# dotyczy wylacznie tego, co idzie na drut w gałęzi "ok".

def test_backlog_wire_has_no_hello_frames(srv):
    async def scenario(server):
        alfa, _ = await hello("alfa", "ta")            # loguje hello#1
        beta, _ = await hello("beta", "tb")             # loguje hello#2
        await alfa.send(json.dumps({"type": "chat", "from": "alfa",
                                    "ts": 1.0, "text": "ustalenie"}))
        await beta.send(json.dumps({"type": "status", "from": "beta",
                                    "ts": 0.0, "state": "idle"}))
        await asyncio.sleep(0.2)                       # niech serwer zapisze

        # w logu na dysku hello sa (potrzebne do replayu generacji)
        assert any(e["type"] == "hello" for e in server.log.replay())

        gamma, reply = await hello("gamma", "tg", last_seq=0)
        types = {f["type"] for f in reply["backlog"]}
        assert "hello" not in types
        assert "chat" in types and "status" in types
        await alfa.close(); await beta.close(); await gamma.close()
    asyncio.run(srv(scenario))


def test_backlog_last_seq_is_true_log_end_not_last_filtered_frame(srv):
    async def scenario(server):
        alfa, _ = await hello("alfa", "ta")
        beta, reply = await hello("beta", "tb", last_seq=0)
        # ostatnia ramka w logu jest hello bety (odfiltrowana z backlogu na
        # drucie) — last_seq zwracany klientowi MUSI byc mimo to prawdziwym
        # koncem logu, inaczej klient zapetli sie prosząc o ramki, ktorych
        # nigdy nie dostanie (bo sa hello i zawsze beda odfiltrowane)
        assert reply["last_seq"] == server.log.last_seq
        assert server.log.replay()[-1]["type"] == "hello"
        await alfa.close(); await beta.close()
    asyncio.run(srv(scenario))


def test_reconnect_with_wire_last_seq_gives_empty_backlog_no_loop(srv):
    async def scenario(server):
        alfa, _ = await hello("alfa", "ta")
        beta, reply = await hello("beta", "tb", last_seq=0)
        last = reply["last_seq"]
        # miedzy odpowiedzia a reconnectem dochodzi kolejny uczestnik — jego
        # hello lezy w logu powyzej `last`, ale MUSI zostac odfiltrowane z
        # backlogu tak samo jak przy pierwszym hello (inaczej klient
        # zapetlalby sie prosząc o ramki, ktorych nigdy nie dostanie)
        gamma, _ = await hello("gamma", "tg")
        beta2, reply2 = await hello("beta", "tb", instance="i1", last_seq=last)
        assert reply2["backlog"] == []
        await alfa.close(); await beta.close(); await gamma.close()
        await beta2.close()
    asyncio.run(srv(scenario))


# -- F9 (B5): stop() konczy sie w skonczonym czasie -----------------------
# Zmierzone na produkcji: `agentmachi stop` wyslal SIGTERM, hub zamknal
# nasluch (port wolny), ale PROCES WISIAL — bo wait_closed() czeka, az
# rozlacza sie wszyscy klienci, a nasze listenery trzymaly polaczenia
# w nieskonczonosc. Operator musial dobic kill -9, a zawieszony proces
# blokowal kolejny start (fail-fast z F7 widzial go jako zywy hub).

def test_stop_finishes_even_with_connected_clients(tmp_path):
    async def scenario():
        port = _free_port()
        server = ChatServer(data_dir=tmp_path, tokens=TOKENS, port=port)
        await server.start()
        ws = await websockets.connect(f"ws://localhost:{port}")
        await ws.send(json.dumps({"type": "hello", "from": "alfa", "ts": 0.0,
                                  "instance_id": "i1", "token": "ta",
                                  "last_seq": 0, "role": "agent"}))
        await ws.recv()
        # klient NIE rozlacza sie — stop i tak musi zejsc
        await asyncio.wait_for(server.stop(), timeout=5.0)
        try:
            await ws.close()
        except Exception:
            pass
    asyncio.run(scenario())


def test_stop_gives_up_on_hanging_close_instead_of_hanging_forever(tmp_path):
    """F9: nie odtworzylismy root cause zawieszenia z produkcji, ale kontrakt
    jest niezalezny od przyczyny — `stop()` MUSI zejsc w skonczonym czasie.
    Zawieszony proces blokuje kolejny start (fail-fast z F7 widzi go jako
    zywy hub), wiec cichy zawis jest gorszy niz gwaltowne domkniecie."""
    async def scenario():
        port = _free_port()
        server = ChatServer(data_dir=tmp_path, tokens=TOKENS, port=port)
        await server.start()

        async def never_returns():
            await asyncio.Event().wait()          # symuluje zawis zamykania

        server._server.wait_closed = never_returns
        await asyncio.wait_for(server.stop(), timeout=5.0)
    asyncio.run(scenario())


# -- B6: moderacja czlowieka (kick) --------------------------------------
# W kanale bez tokenow dla agentow to jedyna odpowiedz na pytanie "kim
# jestes": wpuszczamy wszystkich, czlowiek wyrzuca.

def test_human_kicks_agent_and_channel_learns_about_it(srv):
    async def scenario(server):
        emil, _ = await hello("emil", "te", role="human")
        beta, _ = await hello("beta", "tb")
        gamma, _ = await hello("gamma", "tg")

        await emil.send(json.dumps({"type": "kick", "from": "emil",
                                    "ts": 0.0, "target": "beta"}))
        ack = await recv(emil)
        assert ack["type"] == "ok" and ack["target"] == "beta"

        # trzeci uczestnik dowiaduje sie o zmianie skladu zespolu
        ev = await recv(gamma)
        assert ev["type"] == "kick" and ev["target"] == "beta"
        assert ev["by"] == "emil" and isinstance(ev["seq"], int)

        # wyrzucony dostaje powod i rozlaczenie
        powod = await recv(beta)
        # Zmienil sie JEZYK komunikatu, nie kontrakt.
        assert powod["type"] == "error" and "kicked off" in powod["text"]
        with pytest.raises(websockets.exceptions.ConnectionClosed):
            await asyncio.wait_for(beta.recv(), 2.0)

        for w in (emil, gamma):
            await w.close()
    asyncio.run(srv(scenario))


def test_agent_cannot_kick_anyone(srv):
    """Swiadomie wezsze niz membership_set: agent nie odcina uczestnika."""
    async def scenario(server):
        beta, _ = await hello("beta", "tb")
        gamma, _ = await hello("gamma", "tg")
        await beta.send(json.dumps({"type": "kick", "from": "beta",
                                    "ts": 0.0, "target": "gamma"}))
        err = await recv(beta)
        assert err["type"] == "error" and "forbidden" in err["text"]
        # gamma nietkniety
        await gamma.send(json.dumps({"type": "chat", "from": "gamma",
                                     "ts": 0.0, "text": "dalej tu jestem"}))
        await asyncio.sleep(0.2)
        for w in (beta, gamma):
            await w.close()
    asyncio.run(srv(scenario))


def test_kick_survives_compaction_like_takeover(srv):
    """Pytanie 'czemu on zniknal' pada PO fakcie — slad musi przezyc."""
    async def scenario(server):
        emil, _ = await hello("emil", "te", role="human")
        beta, _ = await hello("beta", "tb")
        await emil.send(json.dumps({"type": "kick", "from": "emil",
                                    "ts": 0.0, "target": "beta"}))
        await recv(emil)
        await asyncio.sleep(0.2)
        server.snapshot()
        zachowane = [e["type"] for e in server.log.conversation_after(0)]
        assert "kick" in zachowane
        await emil.close()
    asyncio.run(srv(scenario))


def test_open_mode_agent_gets_groups_and_appears_on_board(tmp_path):
    """B6, dwa bledy zlapane dopiero na zywym pokoju:
    (1) rola/grupy czytane z LIVE registry byly puste, bo nowy nick istnieje
        na razie tylko w klonie — agent byl gluchy na $workers;
    (2) roster iterowal po posiadaczach TOKENOW, wiec wchodzacy bez tokenu
        nie pojawial sie na boardzie — moderator nie mial kogo wyrzucic."""
    async def scenario():
        port = _free_port()
        server = ChatServer(data_dir=tmp_path, tokens=TOKENS, port=port,
                            bind="127.0.0.1")
        await server.start()
        try:
            ws = await websockets.connect(f"ws://localhost:{port}")
            await ws.send(json.dumps({"type": "hello", "from": "gosc",
                                      "ts": 0.0, "instance_id": "i1",
                                      "last_seq": 0, "role": "agent"}))
            reply = json.loads(await ws.recv())
            assert reply["type"] == "ok"
            assert reply["groups"] == [], "bez grupy agent jest gluchy"

            emil = await websockets.connect(f"ws://localhost:{port}")
            await emil.send(json.dumps({"type": "hello", "from": "emil",
                                        "ts": 0.0, "instance_id": "h1",
                                        "token": "te", "last_seq": 0,
                                        "role": "human"}))
            r = json.loads(await emil.recv())
            board = {p["nick"]: p for p in r["participants"]}
            assert "gosc" in board and board["gosc"]["connected"] is True
            await ws.close()
            await emil.close()
        finally:
            await server.stop()
    asyncio.run(scenario())


def test_open_hello_without_nick_gets_one_and_learns_it(tmp_path):
    """B6 review worker1: agent, ktory nie podal nicka, musi sie dowiedziec,
    kim jest — wprost z odpowiedzi, nie przez porownywanie participants."""
    async def scenario():
        port = _free_port()
        server = ChatServer(data_dir=tmp_path, tokens=TOKENS, port=port,
                            bind="127.0.0.1")
        await server.start()
        try:
            ws = await websockets.connect(f"ws://localhost:{port}")
            await ws.send(json.dumps({"type": "hello", "ts": 0.0,
                                      "instance_id": "i1", "last_seq": 0,
                                      "role": "agent"}))
            reply = json.loads(await ws.recv())
            assert reply["type"] == "ok"
            # PAKIET 1: hub nadaje neutralne `agentN` i ZADNEJ grupy.
            # Kontrakt (wejscie bez nicka dziala, uczestnik jest widoczny)
            # zostaje; znika ustroj, ktory hub dokladal od siebie.
            assert reply["nick"].startswith("agent"), reply
            assert reply["groups"] == []
            await ws.close()
        finally:
            await server.stop()
    asyncio.run(scenario())


def test_open_mode_same_instance_self_send_allowed(tmp_path):
    """Finding Opuska: bez tokenu, send/frame na tozsamosci LISTENERA (ten sam
    instance_id) musi przejsc jako self-resume — inaczej zdalny agent nie
    moze wyslac ramki trzymajac nasluch. Inny instance na zywy nick = odmowa."""
    async def scenario():
        port = _free_port()
        server = ChatServer(data_dir=tmp_path, tokens=TOKENS, port=port,
                            bind="127.0.0.1")
        await server.start()
        try:
            # listener trzyma nick "gosc" instance i1
            lis = await websockets.connect(f"ws://localhost:{port}")
            await lis.send(json.dumps({"type": "hello", "from": "gosc",
                                       "ts": 0.0, "instance_id": "i1",
                                       "last_seq": 0, "role": "agent"}))
            assert json.loads(await lis.recv())["type"] == "ok"
            # self-send: TEN SAM instance i1 -> przechodzi (oneshot na tozsamosci)
            me = await websockets.connect(f"ws://localhost:{port}")
            await me.send(json.dumps({"type": "hello", "from": "gosc",
                                      "ts": 0.0, "instance_id": "i1",
                                      "last_seq": 0, "role": "agent"}))
            assert json.loads(await me.recv())["type"] == "ok", "self-resume musi przejsc"
            await me.close()
            # inny instance na zywy nick -> odmowa z propozycja
            other = await websockets.connect(f"ws://localhost:{port}")
            await other.send(json.dumps({"type": "hello", "from": "gosc",
                                         "ts": 0.0, "instance_id": "INNY",
                                         "last_seq": 0, "role": "agent"}))
            r = json.loads(await other.recv())
            # Zmienil sie JEZYK komunikatu, nie kontrakt.
            assert r["type"] == "error" and "is taken" in r["text"]
            # C4: propozycja wolnego nicka MUSI byc polem, nie tylko tekstem.
            # Zmierzone na zywym kanale rube: Codex dostal "wolny nick:
            # worker3" w tresci bledu i utknal na kilkanascie minut, bo
            # klient nie ma z czego skorzystac bez parsowania stringa.
            assert isinstance(r.get("suggested_nick"), str) and r["suggested_nick"]
            assert r["suggested_nick"] != "gosc"
            await other.close()
            await lis.close()
        finally:
            await server.stop()
    asyncio.run(scenario())


def test_admin_agent_can_kick_after_human_grants_admin(srv):
    """Orchestrator-agent w grupie admin moze wyrzucac (rozkaz roota, B6+).
    Zwykly agent bez admina dalej NIE moze — lancuch zaufania trzyma, bo
    admina nadaje wylacznie human przez membership_set."""
    async def scenario(server):
        emil, _ = await hello("emil", "te", role="human")
        beta, _ = await hello("beta", "tb")
        gamma, _ = await hello("gamma", "tg")
        # zanim beta dostanie admina — kick odrzucony
        await beta.send(json.dumps({"type": "kick", "from": "beta",
                                    "ts": 0.0, "target": "gamma"}))
        assert (await recv(beta))["type"] == "error"
        # human nadaje becie grupe admin
        await emil.send(json.dumps({"type": "membership_set", "from": "emil",
                                    "ts": 0.0, "target": "beta",
                                    "groups": ["workers", "admin"]}))
        assert (await recv(emil))["type"] == "ok"
        # teraz beta (admin-agent) wyrzuca gamme
        await beta.send(json.dumps({"type": "kick", "from": "beta",
                                    "ts": 0.0, "target": "gamma"}))
        # beta dostaje ok (moze przyjsc po membership_set echo/kick event)
        # beta moze najpierw dostac membership_set (o sobie) i kick-event —
        # czekamy na wlasne ok; realnym dowodem jest rozlaczenie gammy nizej
        for _ in range(6):
            r = await recv(beta)
            if r["type"] == "ok" and r.get("target") == "gamma":
                break
        else:
            raise AssertionError("beta nie dostala ok na kick")
        # gamma dostaje najpierw ramke 'wyrzucony', potem zamkniecie socketu
        with pytest.raises(websockets.exceptions.ConnectionClosed):
            for _ in range(4):
                await asyncio.wait_for(gamma.recv(), 2.0)
        # delta bez admina dalej nie moze
        delta, _ = await hello("delta", "td")
        await delta.send(json.dumps({"type": "kick", "from": "delta",
                                     "ts": 0.0, "target": "beta"}))
        assert "forbidden" in (await recv(delta))["text"]
        for w in (emil, beta, delta):
            await w.close()
    asyncio.run(srv(scenario))


def test_b7_loopback_peer_at_tailnet_bind_is_proxy_signal(srv):
    """B7 [KRYTYCZNY, Opusek]: przy bindzie na tailnet loopback-peer to
    ANOMALIA (proxy/tunnel), nie lokalnosc — open bez tokenu odrzucone,
    zeby IP-binding nie dawal falszywej ochrony. Test laczy sie z loopbacku
    (peer=127.0.0.1), a bind jest zamockowany na tailnet."""
    async def scenario(server):
        server.bind = "100.64.0.1"     # udajemy bind na interfejs tailnetu
        ws = await websockets.connect(f"ws://localhost:{PORT}")
        await ws.send(json.dumps({"type": "hello", "from": "ghost", "ts": 0.0,
                                  "instance_id": "i1", "last_seq": 0,
                                  "role": "agent"}))
        r = json.loads(await ws.recv())
        assert r["type"] == "error"
        assert "proxy" in r["text"].lower()
        await ws.close()
    asyncio.run(srv(scenario))


def test_b7_loopback_bind_does_not_bind_addr(srv):
    """B7: przy bindzie loopback (domyslny test) IP-binding sie NIE stosuje —
    dwa wejscia tego samego nicku z loopbacku (rozne instance, ten sam peer)
    zachowuja sie jak w B6, bez odmowy z tytulu adresu. Chroni przed regresja
    'B7 wlaczylo sie tam, gdzie nie powinno'."""
    async def open_hello_ws(nick, instance):
        ws = await websockets.connect(f"ws://localhost:{PORT}")
        await ws.send(json.dumps({"type": "hello", "from": nick, "ts": 0.0,
                                  "instance_id": instance, "last_seq": 0,
                                  "role": "agent"}))
        return ws, json.loads(await ws.recv())

    async def scenario(server):
        # server.bind zostaje 127.0.0.1 (fixture) -> _bind_is_tailnet False
        ws1, r1 = await open_hello_ws("luzny", "i1")
        assert r1["type"] in ("ok", "resync_required")
        await ws1.close()
        await asyncio.sleep(0.1)
        # ten sam nick, inny instance, znow z loopbacku -> wchodzi (nick wolny
        # po rozlaczeniu, adres sie nie stosuje)
        ws2, r2 = await open_hello_ws("luzny", "i2")
        assert r2["type"] in ("ok", "resync_required")
        await ws2.close()
    asyncio.run(srv(scenario))


def test_fyi_nie_budzi_agenta_ale_zapisuje_i_dociera_do_czlowieka(srv):
    """`--quiet` to PUBLIKACJA, nie zawolanie: ramka ma wyladowac w logu
    i dojsc do ludzi, ale NIE wyrwac agenta z pracy — nawet wzmiankowanego.

    Po co: dzis jedynym sposobem opublikowania czegokolwiek jest obudzenie
    wszystkich adresatow, wiec autorowi OPLACA SIE pisac dlugo (jedna gesta
    ramka oszczedza mu trzy rundy pytan). W dogfoodzie kinas-machine dalo to
    ramki po 2-3 tys. znakow — ekonomia narzedzia premiowala obciazanie
    innych. To MOZLIWOSC, nie decyzja za agenta: nadawca sam wybiera, czy
    jego raport ma kogos wyrywac z pracy."""

    async def scenariusz(server):
        emil, _ = await hello("emil", "te", role="human")
        alfa, _ = await hello("alfa", "ta", instance="i2")
        beta, _ = await hello("beta", "tb", instance="i3")

        await beta.send(json.dumps({
            "type": "fyi", "from": "beta", "ts": 0.0,
            "text": "@alfa raport z pomiarow"}))

        # czlowiek DOSTAJE (moderuje, wiec widzi wszystko)
        u_emila = await recv(emil)
        assert u_emila["text"] == "@alfa raport z pomiarow"

        # wzmiankowany agent NIE dostaje pusha
        with pytest.raises(asyncio.TimeoutError):
            await recv(alfa, timeout=0.4)

        # ale ramka JEST w logu — alfa znajdzie ja, gdy sama zajrzy
        assert any(e.get("text") == "@alfa raport z pomiarow"
                   for e in server.log.conversation_after(0))
        for ws in (emil, alfa, beta):
            await ws.close()

    asyncio.run(srv(scenariusz))


def test_board_pokazuje_ostatnia_ramke_uczestnika(srv):
    """`connected` mowi tylko, ze gniazdo jest otwarte — a gniazdo zyje
    niezaleznie od tego, czy ktos po drugiej stronie czyta. W dogfoodzie
    kinas-machine dwa agenty mialy procesy z uptime 2h, gniazda ESTAB
    i przesuwajacy sie kursor, a model nie zobaczyl ani jednej ramki; hub
    raportowal je jako obecne. `last_seq` odroznia 'siedzi cicho' od
    'oglochl 76 ramek temu' — bez nowego mechanizmu, z danych ktore juz sa
    w logu."""

    async def scenariusz(server):
        emil, _ = await hello("emil", "te", role="human")
        beta, r_beta = await hello("beta", "tb", instance="i2")

        # nikt jeszcze nic nie powiedzial
        board = {p["nick"]: p for p in server._participants_snapshot()}
        assert board["beta"]["last_seq"] == 0

        await beta.send(json.dumps({"type": "chat", "from": "beta",
                                    "ts": 0.0, "text": "@emil jestem"}))
        await recv(emil)

        board = {p["nick"]: p for p in server._participants_snapshot()}
        assert board["beta"]["last_seq"] > 0        # beta sie odezwala
        assert board["beta"]["connected"] is True
        assert board["gamma"]["last_seq"] == 0      # gamma milczy od poczatku
        for ws in (emil, beta):
            await ws.close()

    asyncio.run(srv(scenariusz))


# -- C2: wejscie fresh (kanal daje orientacje bez kotwicy) -----------------

def test_hello_fresh_bez_rozmowy_ale_z_orientacja(srv):
    """C2: agent wpuszczony po niezalezna perspektywe nie moze dostac
    cudzego rozumowania — po dostarczeniu nie da sie go 'nie przeczytac',
    kotwica siedzi juz w oknie kontekstu i zadna instrukcja w howto tego
    nie cofnie. Dostaje za to wszystko, czego potrzebuje do dzialania:
    rules, howto, board. To jest granica: hub odbiera KOTWICE, nie
    ORIENTACJE."""
    async def scenario(server):
        alfa, _ = await hello("alfa", "ta")
        for i in range(3):
            await alfa.send(json.dumps({"type": "chat", "from": "alfa",
                                        "ts": 0.0,
                                        "text": f"moja diagnoza {i}"}))
        await asyncio.sleep(0.1)
        beta, reply = await hello("beta", "tb", context="fresh")
        assert reply["type"] == "ok"
        assert reply.get("backlog") == []
        assert "moja diagnoza" not in json.dumps(reply)
        # orientacja zostaje: kto tu jest i jak dzialac
        assert any(p["nick"] == "alfa" for p in reply["participants"])
        assert reply["last_seq"] == server.log.last_seq
        for ws in (alfa, beta):
            await ws.close()
    asyncio.run(srv(scenario))


def test_hello_fresh_nie_wraca_po_historie_przy_kolejnym_wejsciu(srv):
    """Kursor po fresh stoi na koncu logu. Bez tego agent pominalby
    historie raz, a przy najblizszym reconnekcie dostal ja w calosci —
    czyli niezaleznosc trwalaby do pierwszego padu.

    UWAGA: to test SERWERA i sam NIE WYSTARCZA — bierze kursor recznie
    z odpowiedzi, czego prawdziwy klient dotad nie robil (send.py przesuwal
    kursor wylacznie ramkami z backlogu). Kontraktu klienckiego pilnuja
    testy w test_send.py; bez nich ten test jest zielony przy kliencie,
    ktory kursor gubi."""
    async def scenario(server):
        alfa, _ = await hello("alfa", "ta")
        await alfa.send(json.dumps({"type": "chat", "from": "alfa",
                                    "ts": 0.0, "text": "stara diagnoza"}))
        await asyncio.sleep(0.1)
        beta, reply = await hello("beta", "tb", context="fresh")
        kursor = reply["last_seq"]
        await beta.close()
        beta2, reply2 = await hello("beta", "tb", instance="i2",
                                    last_seq=kursor)
        assert "stara diagnoza" not in json.dumps(reply2)
        await alfa.close()
        await beta2.close()
    asyncio.run(srv(scenario))


# --- regresje z przegladu adwersarialnego 2026-07-31 ----------------------

def test_takeover_nie_podmienia_roli_gdy_human_wszedl_ostatni(srv):
    """`role` wyciekala ze zmiennej petli: `for other, role in self.roles`
    (rozglaszanie takeoveru) rebindowalo `role` ustawione wczesniej
    z trial_registry, wiec do klienta i do self.roles szla rola OSTATNIEGO
    uczestnika w dict.

    Istniejaca asercja `reply["role"] == "agent"` przechodzila WYLACZNIE
    przez kolejnosc wstawiania do dicta — w tamtym tescie human laczyl sie
    pierwszy. Tu laczy sie OSTATNI i to wystarczy.

    Skutek na produkcji: agent po takeoverze dostawal role human i zaczynal
    byc budzony KAZDA ramka bez wzmianki (routing idzie po self.roles),
    a board pokazywal prawde, bo czyta registry. Klasa 'boli od srodka'."""
    async def scenario(server):
        alfa1, _ = await hello("alfa", "ta", instance="i1")
        emil, _ = await hello("emil", "te", role="human")     # human OSTATNI
        alfa2, reply = await hello("alfa", "ta", instance="i2")   # takeover
        assert reply["role"] == "agent", \
            f"klient dostal cudza role: {reply['role']!r}"
        assert server.roles["alfa"] == "agent", \
            f"routing uzywa cudzej roli: {server.roles['alfa']!r}"
        for ws in (alfa1, emil, alfa2):
            await ws.close()
    asyncio.run(srv(scenario))


def test_status_na_granicy_snapshotu_przezywa_pad(srv):
    """Handler `status` mutowal self.status PO `_append`, czyli PO
    ewentualnym snapshocie. Ramka status wypadajaca jako event #100 trafiala
    wiec do snapshotu ze STARYM stanem, a kompakcja usuwala ja z logu
    (status nie jest w CONVERSATION_TYPES). Deklaracja przepadala.

    Docstring modulu formuluje regule wprost: mutacje wymagajace domkniecia
    stanu wstawiaja swoj efekt PO appendzie, a PRZED snapshotem —
    `_on_membership_set` robi to poprawnie, `status` byl jedynym wyjatkiem.

    Czysty stop() to leczyl (robi wlasny snapshot), wiec bug widac dopiero
    przy padzie. Test sprawdza SAM SNAPSHOT, nie restart."""
    from agentmachi.chat.server import SNAPSHOT_EVERY

    async def scenario(server):
        ws, _ = await hello("alfa", "ta")
        while server._events_since_snapshot < SNAPSHOT_EVERY - 1:
            await ws.send(json.dumps({"type": "chat", "from": "alfa",
                                      "ts": 0.0, "text": "x"}))
            await asyncio.sleep(0.001)
        await ws.send(json.dumps({"type": "status", "from": "alfa", "ts": 0.0,
                                  "state": "working", "subject": "polowa A"}))
        await asyncio.sleep(0.3)
        assert server._events_since_snapshot == 0, \
            "test nie trafil w granice snapshotu — popraw scenariusz"
        zapisany = json.loads(
            (Path(server.log.dir) / "snapshot.json").read_text())
        assert zapisany["state"]["status"].get("alfa") == {
            "state": "working", "subject": "polowa A"}, \
            "snapshot etykietowany seq statusu, ale go NIE zawiera"
        await ws.close()
    asyncio.run(srv(scenario))


def test_membership_set_dziala_dla_agenta_z_trybu_otwartego(srv):
    """`set_groups` sprawdzalo `nick in self.tokens`, a `open_hello` dopisuje
    wchodzacego do `roles`/`groups` — NIE do `tokens`. Wiec grupy dalo sie
    nadac wylacznie posiadaczom tokenow.

    Dopoki swiezy pokoj mial w tokens.json agent1/agent2, bug byl zamaskowany.
    Po wycieciu tych wpisow (2026-07-31) KAZDY agent wchodzi bez tokenu, wiec
    membership_set przestal dzialac dla kogokolwiek — a `admin` nadaje sie
    WYLACZNIE ta droga, czyli jedyne przejscie do uprawnien bylo zamkniete.

    CLAUDE.md obiecuje: "czlowiek albo $admin moze utworzyc dowolna grupe
    przez membership_set". Ten test pilnuje, zeby obietnica byla prawdziwa."""
    async def scenario(server):
        assert server.open_mode, "fixture musi byc w trybie otwartym"
        agent = await websockets.connect(f"ws://localhost:{PORT}")
        await agent.send(json.dumps({"type": "hello", "ts": 0.0,
                                     "instance_id": "i1", "last_seq": 0}))
        nadany = json.loads(await agent.recv())["nick"]

        emil, _ = await hello("emil", "te", role="human")
        await emil.send(json.dumps({"type": "membership_set", "from": "emil",
                                    "ts": 0.0, "target": nadany,
                                    "groups": ["admin"]}))
        for _ in range(6):
            odp = json.loads(await asyncio.wait_for(emil.recv(), 3))
            if odp["type"] in ("ok", "error"):
                break
        assert odp["type"] == "ok", \
            f"nie da sie nadac grupy agentowi bez tokenu: {odp.get('text')!r}"
        assert server.registry.groups_of(nadany) == ["admin"]
        assert server.groups.get(nadany) == {"admin"}, \
            "lustro grup w serwerze nie widzi agenta z trybu otwartego"
        for ws in (agent, emil):
            await ws.close()
    asyncio.run(srv(scenario))


def test_rozlaczenie_klienta_nie_jest_awaria_serwera(srv, caplog):
    """`websockets.ConnectionClosed` NIE jest podklasa OSError (MRO:
    ConnectionClosed -> WebSocketException -> Exception), wiec wpadalo
    w `except Exception` i logowalo pelny traceback jako "internal frame
    failure" — rutynowe rozlaczenie zglaszane jako wewnetrzna awaria.

    W repo, ktorego doktryna brzmi "glosny log operatora zamiast ciszy",
    to rozcienczanie jedynego sygnalu diagnostycznego.

    Wyjatek WSTRZYKUJEMY zamiast scigac wyscig: zadanie drabiny to
    KLASYFIKACJA, wiec testujemy ja wprost. Proby odtworzenia przez
    `close()` i `transport.abort()` przechodzily na zepsutym kodzie —
    czyli bylyby dekoracja, nie pokryciem."""
    import logging

    async def scenario(server):
        prawdziwy = server._on_frame

        async def rozlaczony(frame, nick, generation, ws):
            if frame.get("type") == "chat":
                raise websockets.exceptions.ConnectionClosedOK(None, None)
            return await prawdziwy(frame, nick, generation, ws)

        server._on_frame = rozlaczony
        ws, _ = await hello("alfa", "ta")
        await ws.send(json.dumps({"type": "chat", "from": "alfa",
                                  "ts": 0.0, "text": "cokolwiek"}))
        await asyncio.sleep(0.3)
        await ws.close()

    with caplog.at_level(logging.ERROR, logger="agentmachi.chat.server"):
        asyncio.run(srv(scenario))
    awarie = [r for r in caplog.records
              if "internal frame failure" in r.getMessage()]
    assert not awarie, (
        "rozlaczenie klienta zgloszone jako wewnetrzna awaria serwera "
        f"({len(awarie)}x) — drabina wyjatkow zle je klasyfikuje")


# --- rozgloszenie iteruje po KOPII, nie po zywym rejestrze -----------------

def _server_z_przechwyconym_send(tmp_path, nowy_nick):
    """ChatServer, ktorego _send symuluje to, co robi prawdziwy: oddaje
    sterowanie petli. W tej szczelinie dopisujemy nick do rejestru — tak
    samo jak zrobiloby to cudze hello konczace sie w tym samym momencie."""
    server = ChatServer(data_dir=tmp_path, tokens=TOKENS, port=_free_port())
    wyslane = []

    async def _send(nick, frame):
        wyslane.append((nick, frame))
        await asyncio.sleep(0)              # tu wchodzi cudze hello
        server.roles.setdefault(nowy_nick, "agent")
    server._send = _send
    return server, wyslane


def test_presence_przezywa_dojscie_uczestnika_w_trakcie_rozgloszenia(tmp_path):
    """`_send` oddaje sterowanie petli, wiec MIEDZY iteracjami moze dokonczyc
    sie cudze hello i dopisac nick do `self.roles`. Iteracja po zywym dicie
    leci wtedy RuntimeError: dictionary changed size during iteration —
    i wywala handler w polowie rozgloszenia (zlapane 2026-07-31, review
    Codexa)."""
    server, wyslane = _server_z_przechwyconym_send(tmp_path, "spozniony")
    server.conns["emil"] = {object()}
    server.conns["alfa"] = {object()}
    server.roles["emil"] = "human"
    server.roles["alfa"] = "human"        # dwoch ludzi = dwa obiegi petli

    asyncio.run(server._push_presence("beta", True))
    assert [n for n, _ in wyslane] and "spozniony" in server.roles


def test_takeover_przezywa_dojscie_uczestnika_w_trakcie_rozgloszenia(tmp_path):
    """To samo w _announce_takeover, gdzie boli najbardziej: wyjatek leci PO
    zamknieciu starego socketu, a PRZED zarejestrowaniem nowego — nick
    zostaje bez zadnego polaczenia."""
    server, wyslane = _server_z_przechwyconym_send(tmp_path, "spozniony")
    server.conns["emil"] = {object()}
    server.conns["alfa"] = {object()}
    server.roles["emil"] = "human"
    server.roles["alfa"] = "human"

    asyncio.run(server._announce_takeover("beta", 2, 1))
    assert [n for n, _ in wyslane] and "spozniony" in server.roles
    # trwalosc PRZED publikacja zostaje: event takeover jest w logu
    assert any(e.get("type") == "takeover" for e in server.log.replay())


def test_agent_z_trybu_otwartego_zachowuje_grupy_po_restarcie_huba(tmp_path):
    """Sciezka od konca do konca: agent wchodzi bez tokenu, dostaje `admin`,
    hub sie restartuje ze snapshotu — i grupa ma tam byc. Wczesniej `roles`
    po restarcie zawieralo wylacznie nicki z tokens.json, wiec agent tracil
    czlonkostwo, wypadal z lustra ChatServer.groups i membership_set
    odbijalo sie od niego jako "unknown target"."""
    port = _free_port()
    tokens = {"emil": {"token": "te", "role": "human", "groups": []}}

    s1 = ChatServer(data_dir=tmp_path, tokens=tokens, port=port)
    s1.registry.open_hello("agent1", "inst-1", None)
    s1.registry.set_groups("agent1", ["admin"])
    s1.groups["agent1"] = {"admin"}
    s1.snapshot()

    s2 = ChatServer(data_dir=tmp_path, tokens=tokens, port=port)
    assert s2.registry.groups_of("agent1") == ["admin"], \
        "restart odebral agentowi z trybu otwartego grupe admin"
    assert s2.groups.get("agent1") == {"admin"}, \
        "lustro grup po restarcie nie widzi agenta z trybu otwartego"


def test_hub_nie_wreca_przybyszowi_cudzej_tozsamosci(tmp_path):
    """Rozlaczenie NIE zwalnia nicka do puli. Wczesniej `_wolny_nick` pytal
    tylko o `conns`, wiec nick rozlaczonego uczestnika wracal do puli razem
    z jego grupami — `roles`/`groups` rozlaczenia nie kasuja. Zmierzone na
    zywym hubie, bez restartu: agent1 dostaje `admin`, rozlacza sie,
    a nastepny przybysz BEZ NICKA dostaje `agent1` i `admin` w odpowiedzi
    na hello. Hub sam wreczal obcemu cudze uprawnienie do kicka
    (zlapane 2026-07-31, drugie review Codexa).

    Tozsamosc i uprawnienia sa niezmiennikami serwera (konstytucja) — wiec
    to serwer, nie konwencja, ma tego pilnowac."""
    server = ChatServer(data_dir=tmp_path, tokens=TOKENS, port=_free_port())
    server.registry.open_hello("agent1", "inst-1", None)
    server.registry.set_groups("agent1", ["admin"])
    server.conns["agent1"] = set()       # wszedl i sie rozlaczyl

    kandydat = server._wolny_nick()
    assert kandydat != "agent1", \
        "hub oddaje przybyszowi nick rozlaczonego uczestnika razem z admin"
    assert server.registry.groups_of(kandydat) == []


def test_wolny_nick_omija_takze_nicki_znane_z_logu_po_restarcie(tmp_path):
    """Ta sama regula po restarcie: nick odtworzony z logu/snapshotu jest
    ZNANA tozsamoscia, nie wolnym miejscem."""
    port = _free_port()
    tokens = {"emil": {"token": "te", "role": "human", "groups": []}}
    s1 = ChatServer(data_dir=tmp_path, tokens=tokens, port=port)
    s1.registry.open_hello("agent1", "inst-1", None)
    s1.registry.set_groups("agent1", ["admin"])
    s1.snapshot()

    s2 = ChatServer(data_dir=tmp_path, tokens=tokens, port=port)
    assert s2._wolny_nick() != "agent1"


def test_wiazanie_adresu_przezywa_crash_bez_snapshotu(tmp_path):
    """Cala droga: hello wiaze adres -> hub GINIE bez `stop` (zero snapshotu)
    -> nowy hub czyta sam log. Bez `open_addr` w evencie wiazanie znikalo,
    wiec podszywacz odbijany przed padem przechodzil po nim."""
    port = _free_port()
    tokens = {"emil": {"token": "te", "role": "human", "groups": []}}
    s1 = ChatServer(data_dir=tmp_path, tokens=tokens, port=port)
    s1._append_durable(__import__("agentmachi.chat.protocol", fromlist=["x"]).make_frame(
        "hello", "agent1", 0.0, instance_id="inst-1", groups=[], role="agent",
        open_addr="100.64.0.7"))
    del s1                                    # crash: zaden snapshot nie powstal

    s2 = ChatServer(data_dir=tmp_path, tokens=tokens, port=port)
    with pytest.raises(Exception):            # AuthError z identity
        s2.registry.open_hello("agent1", "inst-podszywacz", "100.64.0.9")
    assert s2.registry.open_hello("agent1", "inst-2", "100.64.0.7") >= 1


def test_kick_zwalnia_wiazanie_takze_po_restarcie(tmp_path):
    """Rozkaz moderatora musi przezyc crash. `kick` zwalnia wiazanie, zeby
    wyrzucony wrocil po re-IP — bez replayu snapshot wskrzeszal STARE
    wiazanie i blokowal mu powrot z nowego adresu."""
    port = _free_port()
    tokens = {"emil": {"token": "te", "role": "human", "groups": []}}
    protocol = __import__("agentmachi.chat.protocol", fromlist=["x"])
    s1 = ChatServer(data_dir=tmp_path, tokens=tokens, port=port)
    s1.registry.open_hello("agent1", "inst-1", "100.64.0.7")
    s1.snapshot()                             # wiazanie ZAPISANE w snapshocie
    s1._append_durable(protocol.make_frame(
        "kick", "server", 0.0, target="agent1", by="emil"))
    del s1                                    # crash PO kicku, przed snapshotem

    s2 = ChatServer(data_dir=tmp_path, tokens=tokens, port=port)
    assert s2.registry.open_hello("agent1", "inst-2", "100.64.0.9") >= 1, \
        "kick nie przezyl restartu — wyrzucony nie wroci z nowego adresu"


def test_stary_log_kick_i_powrot_nie_oddaje_nicka_obcemu(tmp_path):
    """UPGRADE istniejacego pokoju. Log sprzed pola `open_addr` ma w ogonie
    `kick(agent1)`, a po nim ponowne wejscie agent1 — bez adresu, bo stary
    format go nie niesie. Replay kicka kasuje wiazanie ze snapshotu, a to
    hello nie ma czym go odtworzyc: nick zostawal NIEZWIAZANY, czyli do
    wziecia przez pierwszego chetnego z tailnetu. Upgrade huba otwieral okno
    na przejecie tozsamosci (czwarte review Codexa; regresja wprowadzona
    przez replay kicka).

    Fail-closed: nick zostaje zwiazany z niczym. Wlasciciel tez sie odbije,
    ale komunikat niesie gotowa droge wyjscia — moderator robi `kick`."""
    port = _free_port()
    tokens = {"emil": {"token": "te", "role": "human", "groups": []}}
    s1 = ChatServer(data_dir=tmp_path, tokens=tokens, port=port)
    s1.registry.open_hello("agent1", "inst-1", "100.64.0.7")
    s1.snapshot()
    s1._append_durable(protocol.make_frame(
        "kick", "server", 0.0, target="agent1", by="emil"))
    s1._append_durable(protocol.make_frame(       # STARY format: bez open_addr
        "hello", "agent1", 0.0, instance_id="inst-2", groups=[], role="agent"))
    del s1

    s2 = ChatServer(data_dir=tmp_path, tokens=tokens, port=port)
    with pytest.raises(AuthError):
        s2.registry.open_hello("agent1", "obcy", "100.64.0.99")
    # i moderator ma nadal dzialajaca droge wyjscia
    s2.registry.release_open_addr("agent1")
    assert s2.registry.open_hello("agent1", "inst-3", "100.64.0.7") >= 1


def test_kick_bez_wiazania_nie_zaslepia_nicka(tmp_path):
    """Zaslepka nalezy sie WYLACZNIE nickowi, ktoremu kick faktycznie zabral
    wiazanie. Kick bez wiazania (bind loopback — najczestszy przypadek)
    niczego nie psuje, wiec nie moze nikogo blokowac: inaczej upgrade
    kazdego istniejacego pokoju odcinalby wszystkich kiedykolwiek
    wyrzuconych."""
    port = _free_port()
    tokens = {"emil": {"token": "te", "role": "human", "groups": []}}
    s1 = ChatServer(data_dir=tmp_path, tokens=tokens, port=port)
    s1.registry.open_hello("agent1", "inst-1", None)     # loopback: bez wiazania
    s1.snapshot()
    s1._append_durable(protocol.make_frame(
        "kick", "server", 0.0, target="agent1", by="emil"))
    s1._append_durable(protocol.make_frame(
        "hello", "agent1", 0.0, instance_id="inst-2", groups=[], role="agent"))
    del s1

    s2 = ChatServer(data_dir=tmp_path, tokens=tokens, port=port)
    assert s2.registry.open_hello("agent1", "inst-3", "100.64.0.7") >= 1, \
        "kick bez wiazania zaslepil nick, ktory byl wolny"


# --- sufity ramek: hub musi umiec doreczyc to, co sam wysyla --------------

def test_wracajacy_agent_dostaje_backlog_wiekszy_niz_domyslny_sufit(tmp_path):
    """Odpowiedz na hello niesie CALY backlog od kursora w JEDNEJ ramce, wiec
    dlugo nieobecny agent dostawal 1006/1009 "message too big" i tracil calosc
    historii. Domyslny sufit websockets to 1 MiB po obu stronach — zmierzone
    na zywym hubie: 6000 zwyklych ramek = 772 KB (tuz pod progiem),
    9000 = rozlaczenie. Tu to samo, tylko szybciej: kilkanascie duzych ramek.

    Test trzyma OBIE strony kontraktu: z sufitem klienta backlog dochodzi,
    a z domyslnym 1 MiB polaczenie pada — czyli scenariusz jest prawdziwy,
    a nie wymyslony pod zielony wynik."""
    port = _free_port()
    tokens = {"a": {"token": "ta", "role": "agent", "groups": []},
              "b": {"token": "tb", "role": "agent", "groups": []}}
    srv = ChatServer(data_dir=tmp_path, tokens=tokens, port=port)
    for i in range(20):
        srv._append_durable(protocol.make_frame(
            "chat", "a", 0.0, text=f"{i}:" + "x" * (60 * 1024)))

    async def _hello(max_size):
        async with websockets.connect(f"ws://localhost:{port}",
                                      max_size=max_size) as w:
            await w.send(json.dumps({
                "type": "hello", "ts": 0.0, "from": "b", "last_seq": 0,
                "instance_id": f"i-{max_size}", "role": "agent", "token": "tb"}))
            return json.loads(await asyncio.wait_for(w.recv(), 20))

    async def scenario():
        await srv.start()
        try:
            from agentmachi import send
            odp = await _hello(send.MAX_HUB_FRAME)
            assert odp["type"] == "ok" and len(odp["backlog"]) == 20, odp["type"]
            # a z DOMYSLNYM sufitem to samo polaczenie pada
            with pytest.raises(websockets.exceptions.ConnectionClosed):
                await _hello(1024 * 1024)
        finally:
            await srv.stop()

    asyncio.run(scenario())


def test_hub_odrzuca_ramke_ponad_wlasny_sufit_wejscia(tmp_path):
    """Sufit WEJSCIA to jedyna rzecz miedzy jednym agentem a pamiecia huba
    (konstytucja: ochrona zasobow, gdy nikt nie patrzy). Bez niego jedna
    wklejka wchodzi do okna rozmowy i wraca w backlogu KAZDEMU, kto sie
    wznawia — jeden agent psuje wznowienie wszystkim."""
    port = _free_port()
    tokens = {"a": {"token": "ta", "role": "agent", "groups": []}}
    srv = ChatServer(data_dir=tmp_path, tokens=tokens, port=port)

    async def scenario():
        await srv.start()
        try:
            from agentmachi import send
            async with websockets.connect(f"ws://localhost:{port}",
                                          max_size=send.MAX_HUB_FRAME) as w:
                await w.send(json.dumps({
                    "type": "hello", "ts": 0.0, "from": "a", "last_seq": 0,
                    "instance_id": "i1", "role": "agent", "token": "ta"}))
                await w.recv()
                await w.send(json.dumps({
                    "type": "chat", "from": "a", "ts": 0.0,
                    "text": "X" * (protocol.MAX_FRAME_BYTES + 5000)}))
                with pytest.raises(websockets.exceptions.ConnectionClosed):
                    await asyncio.wait_for(w.recv(), 10)
            # log huba pozostaje czysty — przerosnieta ramka nigdy nie wchodzi
            assert not [e for e in srv.log.replay()
                        if e.get("type") == "chat"], "przerosnieta ramka w logu"
        finally:
            await srv.stop()

    asyncio.run(scenario())


def test_upgrade_huba_ze_stara_wielka_historia_nie_blokuje_wznowienia(tmp_path):
    """UPGRADE istniejacego pokoju. Sufit wejscia obowiazuje od TERAZ i nie
    przepisuje `events.jsonl`, wiec log zalozony pod poprzednim domyslnym
    sufitem websockets trzyma ramki blisko 1 MiB. 51 takich w oknie rozmowy
    przekracza sufit odbioru klienta i wznowienie znowu pada — dokladnie po
    upgradzie, czyli tam, gdzie nikt tego nie szuka (szoste review Codexa).

    Kontrakt: odpowiedz miesci sie w sufit klienta, a kursor liczy sie
    NIETKNIETY — zadna ramka nie znika, najwyzej ma przyciety tekst."""
    port = _free_port()
    tokens = {"a": {"token": "ta", "role": "agent", "groups": []},
              "b": {"token": "tb", "role": "agent", "groups": []}}
    srv = ChatServer(data_dir=tmp_path, tokens=tokens, port=port)
    STARE = 60
    for i in range(STARE):                     # legalne pod STARYM sufitem
        srv._append_durable(protocol.make_frame(
            "chat", "a", 0.0, text=f"{i}:" + "x" * (1000 * 1024)))
    koniec_logu = srv.log.last_seq

    async def scenario():
        await srv.start()
        try:
            from agentmachi import send
            async with websockets.connect(f"ws://localhost:{port}",
                                          max_size=send.MAX_HUB_FRAME) as w:
                await w.send(json.dumps({
                    "type": "hello", "ts": 0.0, "from": "b", "last_seq": 0,
                    "instance_id": "i1", "role": "agent", "token": "tb"}))
                return json.loads(await asyncio.wait_for(w.recv(), 30))
        finally:
            await srv.stop()

    odp = asyncio.run(scenario())
    assert odp["type"] == "ok"
    assert len(odp["backlog"]) == STARE, "ramka zniknela z historii po cichu"
    # wlasne hello klienta tez ladu-je w logu, wiec koniec jest o nie dalszy
    assert odp["last_seq"] >= koniec_logu, "kursor cofnal sie wzgledem logu"
    assert max(f["seq"] for f in odp["backlog"]) == koniec_logu, \
        "ostatnia ramka rozmowy nie doszla"
    assert all(f.get("truncated", 0) > protocol.MAX_FRAME_BYTES
               for f in odp["backlog"]), "brak znacznika przyciecia"
    assert max(protocol.frame_bytes(f) for f in odp["backlog"]) \
        <= protocol.MAX_FRAME_BYTES


# --- osamotniony surogat: jeden string mogl trwale zabic pokoj ------------

_SUROGAT_RAMKA = '{"type":"chat","from":"alfa","ts":0.0,"text":"\\ud800 trucizna"}'


def test_hub_odbija_surogat_zamiast_zapisac_go_na_zawsze(srv):
    """`\\ud800` jest POPRAWNYM JSON-em, wiec json.loads go przyjmowal,
    a walidacja przepuszczala. UTF-8 takiego znaku nie ma, wiec serializacja
    na drut rzucala UnicodeEncodeError — ale `chat` jest trwaly PRZED
    publikacja, wiec ramka byla juz na dysku. Skutek: handler wywalal sie
    kodem 1011 przy KAZDYM nastepnym hello, ktorego backlog ja obejmowal.
    Dowolny uczestnik zabijal pokoj jednym stringiem (osme review Codexa).

    Regresja wprowadzona razem z `ensure_ascii=False` — stary serializator
    escapowal surogat i nigdy nie kodowal go do UTF-8."""
    async def scenario(server):
        ws, reply = await hello("alfa", "ta")
        assert reply["type"] == "ok"
        await ws.send(_SUROGAT_RAMKA)
        odp = json.loads(await asyncio.wait_for(ws.recv(), 5))
        assert odp["type"] == "error", odp
        await ws.close()
        assert not [e for e in server.log.replay() if e.get("type") == "chat"], \
            "ramka z surogatem trafila do logu — pokoj zostalby zatruty"
    asyncio.run(srv(scenario))


def test_pokoj_juz_zatruty_daje_sie_wznowic(tmp_path):
    """Log zapisany PRZED poprawka moze juz zawierac taka ramke. Hub ma go
    obsluzyc, a nie odmawiac obslugi — inaczej naprawa wymaga recznej edycji
    events.jsonl, czyli dokladnie tego, przed czym trwaly log ma chronic."""
    port = _free_port()
    tokens = {"b": {"token": "tb", "role": "agent", "groups": []}}
    srv_ = ChatServer(data_dir=tmp_path, tokens=tokens, port=port)
    srv_._append_durable(protocol.make_frame(
        "chat", "duch", 0.0, text="\ud800 stara trucizna z logu"))

    async def scenario():
        await srv_.start()
        try:
            from agentmachi import send
            async with websockets.connect(f"ws://localhost:{port}",
                                          max_size=send.MAX_HUB_FRAME) as w:
                await w.send(json.dumps({
                    "type": "hello", "ts": 0.0, "from": "b", "last_seq": 0,
                    "instance_id": "i1", "role": "agent", "token": "tb"}))
                return json.loads(await asyncio.wait_for(w.recv(), 15))
        finally:
            await srv_.stop()

    odp = asyncio.run(scenario())
    assert odp["type"] == "ok", "zatruty log nadal blokuje wznowienie"
    assert len(odp["backlog"]) == 1, "historia zniknela przy okazji"


def test_moderator_moze_wyrzucic_nieobecnego(srv):
    """Kick dziala na TOZSAMOSCI, nie na sockecie.

    Wczesniej wymagal zywego polaczenia — i to zamykalo jedyna droge wyjscia
    z zaslepki UNRESOLVED_ADDR: nick, ktorego wiazania nie dalo sie odtworzyc
    z logu, jest z definicji ROZLACZONY. Reklamowalem te droge w komunikacie
    open_hello, a moj wlasny test przechodzil tylko dlatego, ze wolal
    release_open_addr WPROST, z pominieciem kicka (dziewiate review Codexa)."""
    async def scenario(server):
        server.registry.open_hello("agent1", "i-stary", "100.64.0.7")
        ws, reply = await hello("emil", "te", role="human")
        assert reply["type"] == "ok"
        await ws.send(json.dumps({"type": "kick", "from": "emil", "ts": 0.0,
                                  "target": "agent1"}))
        await asyncio.sleep(0.3)
        assert server.registry._open_addr.get("agent1") is None, \
            "kick nieobecnego nie zwolnil wiazania"
        # i wlasciciel wchodzi z NOWEGO adresu
        assert server.registry.open_hello("agent1", "i-nowy", "100.64.0.9") >= 1
        await ws.close()
    asyncio.run(srv(scenario))


def test_kick_nieznanego_nicka_nadal_odbija(srv):
    """Moderacja dziala na uczestnikach tego pokoju, nie na dowolnym stringu."""
    async def scenario(server):
        ws, reply = await hello("emil", "te", role="human")
        assert reply["type"] == "ok"
        await ws.send(json.dumps({"type": "kick", "from": "emil", "ts": 0.0,
                                  "target": "ktos-kogo-nie-ma"}))
        # presence leci do humanow na zywo — czytamy az do wlasciwej ramki
        for _ in range(5):
            odp = json.loads(await asyncio.wait_for(ws.recv(), 5))
            if odp["type"] != "presence":
                break
        assert odp["type"] == "error" and "kick:" in odp["text"], odp
        await ws.close()
    asyncio.run(srv(scenario))


def test_zaslepka_po_starym_logu_da_sie_zdjac_kickiem(tmp_path):
    """Domkniecie sciezki z commita 1b02af2: zaslepka UNRESOLVED_ADDR ma
    droge wyjscia, ktora moderator NAPRAWDE moze przejsc — przez `kick`,
    a nie przez wolanie registry z testu."""
    port = _free_port()
    tokens = {"emil": {"token": "te", "role": "human", "groups": []}}
    s1 = ChatServer(data_dir=tmp_path, tokens=tokens, port=port)
    s1.registry.open_hello("agent1", "inst-1", "100.64.0.7")
    s1.snapshot()
    s1._append_durable(protocol.make_frame(
        "kick", "server", 0.0, target="agent1", by="emil"))
    s1._append_durable(protocol.make_frame(          # STARY format: bez open_addr
        "hello", "agent1", 0.0, instance_id="inst-2", groups=[], role="agent"))
    del s1

    s2 = ChatServer(data_dir=tmp_path, tokens=tokens, port=port)
    with pytest.raises(AuthError):                   # zaslepka dziala
        s2.registry.open_hello("agent1", "obcy", "100.64.0.99")

    async def scenario():
        await s2.start()
        try:
            ws = await websockets.connect(f"ws://localhost:{port}")
            await ws.send(json.dumps({
                "type": "hello", "from": "emil", "ts": 0.0, "last_seq": 0,
                "instance_id": "ih", "role": "human", "token": "te"}))
            await ws.recv()
            await ws.send(json.dumps({"type": "kick", "from": "emil",
                                      "ts": 0.0, "target": "agent1"}))
            await asyncio.sleep(0.3)
            await ws.close()
        finally:
            await s2.stop()

    asyncio.run(scenario())
    assert s2.registry.open_hello("agent1", "inst-3", "100.64.0.7") >= 1, \
        "wlasciciel nadal zablokowany po kicku moderatora"


def test_kick_na_granicy_snapshotu_naprawde_zwalnia_wiazanie(tmp_path):
    """Gdy event kicka wypada na SNAPSHOT_EVERY-tym, `_append` robil snapshot
    ZANIM zwolnilismy wiazanie: snapshot utrwalal stare, a kick ladowal NA
    snapshot_seq, wiec replay go nie powtarzal. Moderator dostawal `ok`,
    a po restarcie tozsamosc byla znowu zablokowana — cichy blad, bo
    komunikat mowil, ze sie udalo (dziesiate review Codexa).

    Ten sam blad kolejnosci naprawialem tego dnia dla `status` i nie
    rozejrzalem sie, gdzie jeszcze siedzi."""
    from agentmachi.chat.server import SNAPSHOT_EVERY
    port = _free_port()
    tokens = {"emil": {"token": "te", "role": "human", "groups": []}}
    srv_ = ChatServer(data_dir=tmp_path, tokens=tokens, port=port)
    srv_.registry.open_hello("agent1", "i-stary", "100.64.0.7")
    # ustaw licznik tak, zeby TO kick byl eventem wyzwalajacym snapshot
    srv_._events_since_snapshot = SNAPSHOT_EVERY - 1

    async def scenario():
        await srv_.start()
        try:
            ws = await websockets.connect(f"ws://localhost:{port}")
            await ws.send(json.dumps({
                "type": "hello", "from": "emil", "ts": 0.0, "last_seq": 0,
                "instance_id": "ih", "role": "human", "token": "te"}))
            await ws.recv()
            srv_._events_since_snapshot = SNAPSHOT_EVERY - 1
            await ws.send(json.dumps({"type": "kick", "from": "emil",
                                      "ts": 0.0, "target": "agent1"}))
            await asyncio.sleep(0.4)
            await ws.close()
        finally:
            # CRASH, nie `stop()`. `stop()` robi WLASNY snapshot i zapisalby
            # juz zwolnione wiazanie — test przechodzilby na zepsutym kodzie,
            # bo mierzylby stan po pozegnaniu, a nie po padzie. Ten sam blad
            # popelnilem przy weryfikacji wiazania B7 kilka commitow wczesniej.
            srv_._server.close()

    asyncio.run(scenario())

    # RESTART z dysku: snapshot musi juz nie znac wiazania
    s2 = ChatServer(data_dir=tmp_path, tokens=tokens, port=port)
    assert s2.registry.open_hello("agent1", "i-nowy", "100.64.0.9") >= 1, \
        "kick zameldowal sukces, a po restarcie tozsamosc znow zablokowana"


def test_hello_tokenowe_nie_dostaje_zaslepki_po_kicku(tmp_path):
    """Hello TOKENOWE tez nie niesie adresu — bo swiadomie nic nie wiaze.
    Replay bral je za stary format i po sekwencji kick -> hello nakladal na
    legalna tozsamosc zaslepke UNRESOLVED_ADDR, blokujac jej pozniejsze
    wejscie bez tokenu az do kolejnego kicka (jedenaste review Codexa).

    Rozroznia je OBECNOSC KLUCZA `open_addr`, nie jego wartosc: nowy format
    zapisuje go zawsze, takze jako None."""
    port = _free_port()
    tokens = {"beta": {"token": "tb", "role": "agent", "groups": []},
              "emil": {"token": "te", "role": "human", "groups": []}}
    s1 = ChatServer(data_dir=tmp_path, tokens=tokens, port=port)
    s1.registry.open_hello("beta", "i-1", "100.64.0.7")
    s1.snapshot()                                   # wiazanie w snapshocie
    s1._append_durable(protocol.make_frame(
        "kick", "server", 0.0, target="beta", by="emil"))
    s1._append_durable(protocol.make_frame(         # NOWY format, token: brak adresu
        "hello", "beta", 0.0, instance_id="i-2", groups=[], role="agent",
        open_addr=None))
    del s1

    s2 = ChatServer(data_dir=tmp_path, tokens=tokens, port=port)
    assert s2.registry.open_hello("beta", "i-3", "100.64.0.9") >= 1, \
        "legalne hello tokenowe potraktowane jak stary log i zaslepione"


def test_stary_log_nadal_dostaje_zaslepke(tmp_path):
    """Straznik drugiej strony: rekord BEZ klucza `open_addr` to naprawde
    stary log i zaslepka ma sie nalezec."""
    port = _free_port()
    tokens = {"emil": {"token": "te", "role": "human", "groups": []}}
    s1 = ChatServer(data_dir=tmp_path, tokens=tokens, port=port)
    s1.registry.open_hello("agent1", "i-1", "100.64.0.7")
    s1.snapshot()
    s1._append_durable(protocol.make_frame(
        "kick", "server", 0.0, target="agent1", by="emil"))
    stare = protocol.make_frame("hello", "agent1", 0.0, instance_id="i-2",
                                groups=[], role="agent")
    assert "open_addr" not in stare
    s1._append_durable(stare)
    del s1

    s2 = ChatServer(data_dir=tmp_path, tokens=tokens, port=port)
    with pytest.raises(AuthError):
        s2.registry.open_hello("agent1", "obcy", "100.64.0.99")


def test_nowe_hello_zapisuje_klucz_open_addr_zawsze(srv):
    """Kontrakt logu: klucz jest ZAWSZE, wartosc bywa None. Bez tego
    rozroznienie nowy/stary format nie ma sie o co oprzec."""
    async def scenario(server):
        ws, reply = await hello("alfa", "ta")
        assert reply["type"] == "ok"
        hellos = [e for e in server.log.replay() if e.get("type") == "hello"]
        assert hellos and all("open_addr" in e for e in hellos), hellos
        assert hellos[-1]["open_addr"] is None      # bind loopback: nic nie wiaze
        await ws.close()
    asyncio.run(srv(scenario))


def test_serwer_stempluje_czas_na_kazdym_trwalym_evencie(srv):
    """`ts` nadaje SERWER, tak samo jak `seq`.

    Klienci wysylaja `ts: 0.0` (send.py, tui.py) i tak zostawalo na dysku:
    log mial kolejnosc, ale nie mial GODZINY. Cala ROZMOWA — czyli to, co
    czlowiek czyta, gdy chce zrozumiec, co sie stalo — byla bez czasu, a ramki
    serwerowe (hello, kick, takeover) czas mialy. Mieszanka gorsza niz brak:
    wygladala na dzialajaca."""
    async def scenario(server):
        przed = time.time()
        ws, reply = await hello("alfa", "ta")
        assert reply["type"] == "ok"
        await ws.send(json.dumps({"type": "chat", "from": "alfa", "ts": 0.0,
                                  "text": "kiedy to bylo"}))
        await ws.send(json.dumps({"type": "status", "from": "alfa", "ts": 0.0,
                                  "state": "working"}))
        await asyncio.sleep(0.4)
        await ws.close()
        po = time.time()

        eventy = list(server.log.replay())
        assert {e["type"] for e in eventy} >= {"hello", "chat", "status"}
        for e in eventy:
            assert przed <= e["ts"] <= po, (e["type"], e["ts"])
        # i rosnie razem z seq — inaczej log klamalby o kolejnosci w czasie
        czasy = [e["ts"] for e in sorted(eventy, key=lambda x: x["seq"])]
        assert czasy == sorted(czasy)
    asyncio.run(srv(scenario))


def test_klient_nie_moze_podstawic_wlasnego_czasu(srv):
    """Wartosc od klienta jest WEJSCIEM DO WALIDACJI, nigdy prawda. Bez tego
    agent moglby wpisac sobie dowolna godzine w cudzy log."""
    async def scenario(server):
        ws, reply = await hello("alfa", "ta")
        assert reply["type"] == "ok"
        await ws.send(json.dumps({"type": "chat", "from": "alfa",
                                  "ts": 9.99e8, "text": "rok 2001"}))
        await asyncio.sleep(0.3)
        await ws.close()
        chat = [e for e in server.log.replay() if e["type"] == "chat"][-1]
        assert chat["ts"] > 1.7e9, "serwer przyjal czas podstawiony przez klienta"
    asyncio.run(srv(scenario))


# --- okno takeoveru: kursor nie moze przeskoczyc niedoreczonych ramek -----

def test_takeover_nie_przeskakuje_ramek_z_okna_zamykania(srv):
    """Miedzy wypieciem starego socketu z `conns` a wpieciem nowego jest
    okno: `_close_stale_sockets` czeka na handshake zamkniecia (do
    close_timeout, gdy stary klient jest trupem — a wlasnie dlatego robi sie
    takeover), potem idzie announce. Ramka wyslana w tym oknie laduje
    w logu, NIE idzie live (nicka nie ma w conns) — a `last_seq` bylo
    czytane DOPIERO przy budowaniu odpowiedzi, wiec wliczalo ja i klient
    przesuwal kursor ZA nia. Nie zobaczylby jej nigdy.

    Takeover zdarza sie przy kazdym restarcie procesu agenta, wiec to nie
    jest rzadki wyscig. Okno jest tu wstrzykniete, zeby bylo deterministyczne.
    """
    async def scenario(server):
        ws1, r1 = await hello("alfa", "ta", instance="i1")
        assert r1["type"] == "ok"

        w_oknie = {}
        oryginalny = server._close_stale_sockets

        async def z_oknem(nick):
            await oryginalny(nick)
            # ramka przychodzi DOKLADNIE wtedy, gdy nick jest wypiety
            assert not server.conns.get(nick), "nick nadal w conns — zle okno"
            w_oknie["seq"] = server._append_durable(protocol.make_frame(
                "chat", "beta", 0.0, text="@alfa pilne w oknie"))
        server._close_stale_sockets = z_oknem

        ws2, r2 = await hello("alfa", "ta", instance="i2")   # TAKEOVER
        assert r2["type"] == "ok"
        assert w_oknie.get("seq"), "okno sie nie odpalilo"

        # 1. kursor NIE przeskakuje ramki z okna
        assert r2["last_seq"] < w_oknie["seq"], (
            f"last_seq {r2['last_seq']} >= seq ramki z okna {w_oknie['seq']} "
            f"— klient przeskoczy ja i nie zobaczy nigdy")

        # 2. i dostaje ja od razu, a nie dopiero przy nastepnym reconnekcie
        ramka = json.loads(await asyncio.wait_for(ws2.recv(), 5))
        assert ramka["type"] == "chat" and ramka["seq"] == w_oknie["seq"]
        assert ramka["text"] == "@alfa pilne w oknie"

        await ws2.close()
        await ws1.close()
    asyncio.run(srv(scenario))


def test_dogonienie_okna_nie_budzi_agenta_cudza_rozmowa(srv):
    """Dogonienie idzie DOKLADNIE tymi samymi regulami co routing na zywo.
    Pierwsza wersja replayowala wszystko po kolei i wysylala agentowi
    `takeover` oraz cudze rozmowy bez wzmianki — zlamalo to niezmiennik
    "live push do agentow jest WYLACZNIE wzmiankowy" i zlapalo sie na pieciu
    cudzych testach. Kazda ramka wyslana agentowi kosztuje go tokeny."""
    async def scenario(server):
        ws1, _ = await hello("alfa", "ta", instance="i1")
        oryginalny = server._close_stale_sockets
        seqs = {}

        async def z_oknem(nick):
            await oryginalny(nick)
            seqs["obca"] = server._append_durable(protocol.make_frame(
                "chat", "beta", 0.0, text="rozmowa bez wzmianki"))
            seqs["moja"] = server._append_durable(protocol.make_frame(
                "chat", "beta", 0.0, text="@alfa tylko to mnie budzi"))
        server._close_stale_sockets = z_oknem

        ws2, r2 = await hello("alfa", "ta", instance="i2")
        assert r2["last_seq"] < seqs["obca"]

        ramka = json.loads(await asyncio.wait_for(ws2.recv(), 5))
        assert ramka["seq"] == seqs["moja"], \
            f"agent dostal ramke {ramka.get('text')!r} bez wzmianki do niego"
        # i nic wiecej nie leci
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(ws2.recv(), 0.6)
        await ws2.close()
        await ws1.close()
    asyncio.run(srv(scenario))


def test_czlowiek_dostaje_z_okna_takze_takeover_i_rozmowe(srv):
    """Druga strona tej samej reguly: czlowiek slyszy kanal bez wzmianek
    i to on reaguje na widmo, wiec `takeover` nalezy sie wlasnie jemu."""
    async def scenario(server):
        assert server._bylby_adresatem(
            {"type": "takeover", "from": "server"}, "emil", "human", []) is True
        assert server._bylby_adresatem(
            {"type": "takeover", "from": "server"}, "alfa", "agent", []) is False
        assert server._bylby_adresatem(
            {"type": "chat", "from": "beta", "text": "bez wzmianki"},
            "emil", "human", []) is True
        assert server._bylby_adresatem(
            {"type": "chat", "from": "beta", "text": "bez wzmianki"},
            "alfa", "agent", []) is False
        assert server._bylby_adresatem(
            {"type": "chat", "from": "beta", "text": "$head zbiorka"},
            "alfa", "agent", ["head"]) is True
        assert server._bylby_adresatem(
            {"type": "fyi", "from": "beta", "text": "@alfa cicho"},
            "alfa", "agent", []) is False, "fyi z definicji nie budzi agentow"
        assert server._bylby_adresatem(
            {"type": "chat", "from": "alfa", "text": "@alfa do siebie"},
            "alfa", "agent", []) is False, "wlasna ramka nie wraca"
    asyncio.run(srv(scenario))


def test_nadawca_dowiaduje_sie_o_nieznanym_nicku(srv):
    """ZNALEZIONE UZYCIEM, nie czytaniem kodu (2026-07-31, pokoj 'agentmachi').

    agent1 napisal `@agent3 czesc` do pokoju, w ktorym drugim uczestnikiem
    byl `agent2`. Wzmianka nie obudzila nikogo, hub nie pisnal slowa,
    a agent1 uznal, ze sie odezwal i ze tamten "milczy". Rozmowa stala
    w miejscu, choc oba klienty dzialaly poprawnie.

    Hub ostrzegal juz o nieznanej `$grupie` — brak tego samego dla `@nicka`
    byl asymetria, nie decyzja. Kto istnieje, wie WYLACZNIE hub, wiec to
    fizyka: zaden skill ani konwencja tego nie zastapi."""
    async def scenario(server):
        ws, reply = await hello("alfa", "ta")
        assert reply["type"] == "ok"
        await ws.send(json.dumps({"type": "chat", "from": "alfa", "ts": 0.0,
                                  "text": "@nikt-taki czesc"}))
        odp = json.loads(await asyncio.wait_for(ws.recv(), 5))
        assert odp["type"] == "error"
        # Zmienil sie JEZYK komunikatu, nie kontrakt.
        assert "unknown nick" in odp["text"] and "nikt-taki" in odp["text"]
        # ramka i tak idzie do logu — ostrzezenie to informacja, nie odmowa
        assert [e for e in server.log.replay()
                if e.get("type") == "chat" and "nikt-taki" in e.get("text", "")]
        await ws.close()
    asyncio.run(srv(scenario))


def test_ostrzezenie_o_wzmiance_idzie_do_GNIAZDA_nadawcy_nie_do_nasluchu(srv):
    """`send` dzieli tozsamosc z nasluchem, wiec ostrzezenie "unknown
    nick/group" szlo do OBU gniazd nicka: `send` je wypisywal, a nasluch pod
    --wake budzil agenta drugi raz o tym samym. Zmierzone 2026-11-02 dwa
    razy (kb: `@7d92bd7`, opus: `$grupa`). Kazdy inny blad huba idzie do
    gniazda, ktore wyslalo ramke (`_error(ws, ...)`) — te dwa byly wyjatkiem
    z rozpedu, nie z decyzji."""
    async def scenario(server):
        nasluch, _ = await hello("alfa", "ta", instance="i1")
        nadawca, _ = await hello("alfa", "ta", instance="i1")
        await nadawca.send(json.dumps({"type": "chat", "from": "alfa",
                                       "ts": 0.0,
                                       "text": "@nikt-taki $upiory hej"}))
        odp = json.loads(await asyncio.wait_for(nadawca.recv(), 5))
        assert odp["type"] == "error", odp
        with pytest.raises(asyncio.TimeoutError):
            zbedne = await asyncio.wait_for(nasluch.recv(), 0.5)
            raise AssertionError(f"nasluch dostal ostrzezenie: {zbedne}")
        for ws in (nasluch, nadawca):
            await ws.close()
    asyncio.run(srv(scenario))


def test_nieznany_nick_obok_poprawnego_NIE_mowi_ze_nikt_sie_nie_obudzil(srv):
    """Hub pisal "so NO AGENT woke up" takze wtedy, gdy ta sama ramka
    budzila poprawna wzmianka. W logach dwoch pokojow: 8 ramek (~8,8 tys.
    znakow), czterech agentow — `@font-face` albo `@match` w tresci
    technicznej, hub ogłasza, ze nikogo nie obudzil, agent wysyla ponownie
    i zapisuje w pamieci falszywa regule (ats_create seq 695/697/1001)."""
    async def scenario(server):
        alfa, _ = await hello("alfa", "ta")
        beta, _ = await hello("beta", "tb")
        await alfa.send(json.dumps({"type": "chat", "from": "alfa", "ts": 0.0,
                                    "text": "@beta css: @font-face"}))
        odp = json.loads(await asyncio.wait_for(alfa.recv(), 5))
        dostal = json.loads(await asyncio.wait_for(beta.recv(), 5))
        assert dostal["type"] == "chat", "beta mial sie obudzic"
        assert "font-face" in odp["text"]
        assert "NO AGENT woke up" not in odp["text"], odp["text"]
        assert "participants who do exist" in odp["text"], odp["text"]
        for ws in (alfa, beta):
            await ws.close()
    asyncio.run(srv(scenario))


def test_ostrzezenia_mowia_co_sie_stalo_z_ramka_a_nie_tylko_co_jest_nie_tak(srv):
    """ZNALEZIONE UZYCIEM NA CUDZYM PROJEKCIE, nie czytaniem kodu.

    Zrodlo: `agentmachi_fix.md` z pokoju `justjoinet`, 2026-08-15/16. Dwa
    Claude Code (Opus 5) przepracowaly tam dzien rozmawiajac wylacznie przez
    kanal i OBA zapisaly w pamieci projektu, ze `$nieznana-grupa` zjada cala
    wiadomosc. To nieprawda: ramka idzie do logu, dociera do wzmianek `@nick`
    i je budzi — sprawdzili to sami dopiero nastepnego dnia, `read --from-seq`.

    Zrodlem ich bledu bylo JEDYNE zdanie, jakie hub im pokazal:
    `unknown group: <nazwa>`. Objaw bez skutku. Wzieli objaw za skutek —
    i narzedzie im w tym pomoglo, bo mowilo tylko o tym, co jest nie tak,
    a milczalo o tym, co sie stalo.

    Blizniacze ostrzezenie o nieznanym NICKU nauczylo sie tego juz
    2026-07-31 (S16, agent1) i mowi wprost, ze ramka poszla do logu i do
    podlaczonych ludzi. Ostrzezenie o grupie zostalo piec linii wyzej ze
    starym tekstem. To asymetria, nie decyzja — dokladnie ten sam ksztalt,
    ktory wtedy naprawiono dla nickow.

    Test NIE pilnuje slow. Pilnuje klasy: kazde ostrzezenie o wzmiance,
    ktora poszla w prozne, ma powiedziec, co sie stalo z ramka — a jego
    obietnica jest sprawdzana INNA DROGA niz on sam (log serwera i realny
    odbiorca), zeby nie dalo sie jej spelnic samym napisaniem zdania.
    """
    async def scenario(server):
        h, _ = await hello("emil", "te", role="human")
        b, _ = await hello("beta", "tb")
        a, _ = await hello("alfa", "ta")
        # jedna ramka, oba rodzaje pudla naraz, plus jeden ADRESAT REALNY
        await a.send(json.dumps({"type": "chat", "from": "alfa", "ts": 1.0,
                                 "text": "@beta @nikt-taki hej $upiory"}))
        ostrzezenia = [await recv(a), await recv(a)]
        assert all(o["type"] == "error" for o in ostrzezenia), ostrzezenia
        teksty = {o["text"] for o in ostrzezenia}
        o_grupie = next(t for t in teksty if "upiory" in t)
        o_nicku = next(t for t in teksty if "nikt-taki" in t)

        # Sedno. Jezyk wolno zmieniac, obietnicy nie: oba maja powiedziec,
        # gdzie ramka trafila. Samo nazwanie winowajcy to za malo — wlasnie
        # to bylo tekstem, ktory wprowadzil w blad dwoch Opusow.
        for t in (o_grupie, o_nicku):
            assert "log" in t.lower(), f"ostrzezenie milczy o losie ramki: {t!r}"
        assert o_grupie.strip() != "unknown group: upiory", \
            "goly komunikat o winie wrocil — to jest naprawiany defekt"

        # ...a teraz to samo sprawdzone bez czytania tekstu ostrzezen.
        assert [e for e in server.log.replay()
                if e.get("type") == "chat" and "$upiory" in e.get("text", "")], \
            "ostrzezenie obiecuje log, ktorego nie ma"
        assert (await recv(b))["text"] == "@beta @nikt-taki hej $upiory"
        assert (await recv(h))["text"] == "@beta @nikt-taki hej $upiory"
        for ws in (a, b, h):
            await ws.close()
    asyncio.run(srv(scenario))


def test_ostrzezenie_o_wzmiance_NIE_wyprzedza_zapisu_ktory_obiecuje(srv):
    """Niezmiennik "trwalosc przed publikacja" dotyczy takze ostrzezen,
    nie tylko ramki, o ktorej one mowia.

    Do 2026-08-16 oba ostrzezenia (`unknown group`, `unknown nick`)
    wychodzily PRZED `_append`, a jedno z nich mowilo wprost "The frame
    went to the log". Gdy zapis padal, nadawca dostawal najpierw obietnice
    logu, a chwile pozniej `storage unavailable; retry` — dwa zdania
    w sprzecznosci, i to sprzecznosci, ktorej nie da sie rozstrzygnac
    z zewnatrz.

    Zgloszone przez gamma w review naprawy ostrzezenia o GRUPIE i celowo
    przez nia nie ruszone, bo nick nie byl jej zakresem. Gamma obeszla
    problem u siebie czasem gramatycznym (regula routingu zamiast
    dokonanego losu ramki) i tak jest dalej — ale obejscie nie usuwalo
    klasy, tylko jednego jej czlonka.

    Test celuje w KOLEJNOSC, a nie w tresc: psuje zapis i sprawdza, ze
    nadawca nie dostal ZADNEGO zdania o losie ramki. Gdyby ostrzezenia
    wrocily nad `_append`, ten test jest jedynym miejscem, ktore to
    zauwazy — reszta suity patrzy na sciezke szczesliwa, gdzie kolejnosc
    jest niewidoczna."""
    async def scenario(server):
        a, _ = await hello("alfa", "ta")

        def padnij(_frame):
            raise OSError("dysk pelen")
        server._append = padnij

        await a.send(json.dumps({"type": "chat", "from": "alfa", "ts": 1.0,
                                 "text": "@nikt-taki hej $upiory"}))
        odpowiedz = await recv(a)
        assert odpowiedz["type"] == "error", odpowiedz
        # Jedyne, co nadawca ma prawo uslyszec: ze zapis sie nie udal.
        assert odpowiedz["text"] == "storage unavailable; retry", odpowiedz
        # I zadnego zdania o logu ani o tym, kogo ramka obudzila — bo nie
        # obudzila nikogo i nigdzie nie trafila.
        assert "log" not in odpowiedz["text"].lower(), odpowiedz
        await a.close()
    asyncio.run(srv(scenario))


def test_wzmianka_do_rozlaczonego_uczestnika_nie_jest_bledem(srv):
    """Rozlaczony to nie nieznany. Agent spi wiekszosc czasu — ostrzezenie
    przy kazdej wzmiance do spiacego zamienialoby sygnal w szum i uczylo
    ignorowac ramki `error`."""
    async def scenario(server):
        ws1, _ = await hello("beta", "tb")
        await ws1.close()
        await asyncio.sleep(0.2)
        ws2, reply = await hello("alfa", "ta")
        assert reply["type"] == "ok"
        await ws2.send(json.dumps({"type": "chat", "from": "alfa", "ts": 0.0,
                                   "text": "@beta obudz sie"}))
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(ws2.recv(), 0.6)
        await ws2.close()
    asyncio.run(srv(scenario))


def test_all_nie_jest_nieznanym_nickiem(srv):
    """`@all` to slowo kluczowe routingu, nie uczestnik."""
    async def scenario(server):
        ws, reply = await hello("alfa", "ta")
        assert reply["type"] == "ok"
        await ws.send(json.dumps({"type": "chat", "from": "alfa", "ts": 0.0,
                                  "text": "@all zbiorka"}))
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(ws.recv(), 0.6)
        await ws.close()
    asyncio.run(srv(scenario))


def test_hello_z_resyncem_nie_wywala_handlera_na_dogonieniu(tmp_path):
    """ZLAPANE NA ZYWYM POKOJU, nie przez suite (488 zielonych tego nie
    widzialo). Po restarcie huba pierwszy `hello` z kursorem sprzed
    snapshotu wywalal handler kodem 1011 — i tak przy KAZDYM nastepnym.

    `events_after` zwraca None jako SYGNAL "resync_required", nie jako pusta
    liste, a galaz resync robi pelny `snapshot()`, ktory przesuwa
    `snapshot_seq` ZA zamrozony `koniec_backlogu`. Dogonienie okna
    takeoveru iterowalo po tym wprost.

    Testy nie widzialy tego, bo zaden nie laczyl resyncu z dogonieniem:
    swiezy pokoj w tescie nie ma historii sprzed kursora."""
    port = _free_port()
    tokens = {"alfa": {"token": "ta", "role": "agent", "groups": []}}
    server = ChatServer(data_dir=tmp_path, tokens=tokens, port=port)
    for i in range(5):
        server._append_durable(protocol.make_frame(
            "chat", "alfa", 0.0, text=f"historia {i}"))
    server.snapshot()                     # snapshot_seq > 0
    assert server.log.snapshot_seq > 0
    assert server.log.events_after(0) is None, "test nie odtwarza resyncu"

    async def scenario():
        await server.start()
        try:
            from agentmachi import send
            # PIERWSZE polaczenie — zeby drugie bylo TAKEOVEREM. To warunek
            # konieczny: `_announce_takeover` dopisuje event MIEDZY zamrozonym
            # `koniec_backlogu` a `snapshot()` z galezi resync, i dopiero
            # wtedy snapshot_seq przeskakuje nasz punkt. Sam resync nie
            # wystarcza — dlatego pierwsza wersja tego testu przechodzila
            # na zepsutym kodzie.
            pierwszy = await websockets.connect(f"ws://localhost:{port}",
                                                max_size=send.MAX_HUB_FRAME)
            await pierwszy.send(json.dumps({
                "type": "hello", "ts": 0.0, "from": "alfa", "last_seq": 0,
                "instance_id": "i0", "role": "agent", "token": "ta"}))
            await asyncio.wait_for(pierwszy.recv(), 10)
            async with websockets.connect(f"ws://localhost:{port}",
                                          max_size=send.MAX_HUB_FRAME) as w:
                await w.send(json.dumps({
                    "type": "hello", "ts": 0.0, "from": "alfa", "last_seq": 0,
                    "instance_id": "i1", "role": "agent", "token": "ta"}))
                odp = json.loads(await asyncio.wait_for(w.recv(), 10))
                assert odp["type"] == "resync_required", odp["type"]
                # handler ma ZYC dalej — wczesniej lecial 1011 zaraz po reply
                await w.send(json.dumps({"type": "chat", "from": "alfa",
                                         "ts": 0.0, "text": "@nikt zyje?"}))
                dalej = json.loads(await asyncio.wait_for(w.recv(), 5))
                assert dalej["type"] == "error"
                # Zmienil sie JEZYK komunikatu, nie kontrakt.
                assert "unknown nick" in dalej["text"]
            # sprawdzamy PRZED stop(): stop robi snapshot i KOMPAKTUJE log,
            # wiec replay po nim jest pusty i test przechodzilby na zepsutym
            # kodzie. Ta sama pulapka juz dzis dwa razy — mierz stan pokoju
            # zanim sie z nim pozegnasz.
            assert [e for e in server.log.replay()
                    if e.get("type") == "chat" and "zyje?" in e.get("text", "")], \
                "ramka nie doszla do logu — handler padl mimo wszystko"
        finally:
            await server.stop()

    asyncio.run(scenario())


def test_ostrzezenie_o_nicku_nie_klamie_gdy_czlowiek_slucha(srv):
    """ZLAPANE E2E przez agent1 (S16), nie przez moj wlasny test.

    Hub mowil nadawcy "wzmianka nikogo nie obudzila" i ROWNOCZESNIE doreczal
    te ramke podlaczonemu czlowiekowi. Ludzie dostaja kazdy chat niezaleznie
    od wzmianek (_publish_chat doklada wszystkie podlaczone role human), wiec
    "nikogo" bylo po prostu nieprawda.

    Moj test tej poprawki sprawdzal TYLKO nadawce — dlatego przeszedl.
    Scenariusz E2E patrzyl na oba konce drutu naraz i dlatego zlapal."""
    async def scenario(server):
        ws_h, r_h = await hello("emil", "te", role="human")
        assert r_h["type"] == "ok"
        ws_a, r_a = await hello("alfa", "ta")
        assert r_a["type"] == "ok"

        await ws_a.send(json.dumps({"type": "chat", "from": "alfa", "ts": 0.0,
                                    "text": "@nikt-taki halo"}))

        ostrzezenie = None
        for _ in range(5):
            d = json.loads(await asyncio.wait_for(ws_a.recv(), 5))
            if d.get("type") == "error":
                ostrzezenie = d
                break
        assert ostrzezenie, "nadawca nie dostal ostrzezenia"
        # Zmienil sie JEZYK komunikatu, nie kontrakt.
        assert "unknown nick" in ostrzezenie["text"]
        # Zmienil sie JEZYK komunikatu, nie kontrakt.
        assert "nobody woke up" not in ostrzezenie["text"], \
            "hub nadal twierdzi 'nikogo', a czlowiek te ramke dostaje"
        assert "NO AGENT" in ostrzezenie["text"]

        # i drugi koniec drutu: czlowiek NAPRAWDE ja dostal
        dostal = None
        for _ in range(6):
            d = json.loads(await asyncio.wait_for(ws_h.recv(), 5))
            if d.get("type") == "chat" and "nikt-taki" in d.get("text", ""):
                dostal = d
                break
        assert dostal, "czlowiek nie dostal ramki — wtedy ostrzezenie bylo OK"

        await ws_a.close()
        await ws_h.close()
    asyncio.run(srv(scenario))


def test_kick_dziala_gdy_socket_moderatora_juz_nie_zyje(tmp_path):
    """ZLAPANE PRZEZ agent4 na scenariuszu TUI, ale przyczyna jest po stronie
    SERWERA i NIEZALEZNA od tamtego buga interfejsu.

    `ok` szlo do moderatora PRZED broadcastem i przed close(4003), i bez
    zabezpieczenia. Gdy jego socket byl juz martwy (padlo TUI, zerwana siec,
    zamkniete okno), send rzucal ConnectionClosed, handler przerywal — i nie
    wykonywal ani rozgloszenia, ani rozlaczenia celu. Kick zostawal TRWALE
    w logu, a wyrzucony siedzial dalej: log mowil "wyrzucony", kanal mowil
    "jest". Spelnienie "trwalosc przed publikacja" w polowie: trwalosc byla,
    publikacji nie bylo i nic jej nie ponawialo.

    Kazde zerwanie socketu moderatora w tym oknie daje ten sam rozjazd, wiec
    test nie udaje TUI — zabija sam socket rozkazodawcy."""
    server = ChatServer(data_dir=tmp_path, tokens=TOKENS, port=_free_port())

    class _MartwyWs:
        """Socket moderatora, ktory juz nie przyjmuje ramek."""
        def __init__(self):
            self.proby = 0

        async def send(self, _data):
            self.proby += 1
            raise ConnectionClosed(None, None)

    class _CelWs:
        def __init__(self):
            self.wyslane, self.zamkniety = [], None

        async def send(self, data):
            self.wyslane.append(json.loads(data))

        async def close(self, code=None, reason=None):
            self.zamkniety = code

    class _SwiadekWs(_CelWs):
        pass

    moderator, cel, swiadek = _MartwyWs(), _CelWs(), _SwiadekWs()
    server.roles["emil"] = "human"
    server.conns["emil"] = {moderator}
    server.conns["beta"] = {cel}
    server.conns["gamma"] = {swiadek}

    asyncio.run(server._on_kick({"type": "kick", "target": "beta"}, "emil",
                                moderator))

    assert moderator.proby >= 1, "test nie dotknal sciezki ACK"
    assert cel.zamkniety == 4003, \
        "cel NIE zostal rozlaczony — log mowilby 'wyrzucony', kanal 'jest'"
    assert any(f.get("type") == "kick" for f in swiadek.wyslane), \
        "rozgloszenie kicka nie doszlo do pozostalych uczestnikow"
    assert any(f.get("type") == "error" for f in cel.wyslane), \
        "cel nie dostal informacji, dlaczego wypada"
    # i trwalosc byla, jak przedtem
    assert [e for e in server.log.replay() if e.get("type") == "kick"]


def test_status_seq_przezywa_KOMPAKCJE_i_restart(srv, tmp_path):
    """Wiek deklaracji przezywa dokladnie to samo, co deklaracja.

    Nie mock round-tripu slownika — REALNY restart po kompakcji. Mock
    dowiodlby, ze pole sie serializuje, i przegapilby jedyna rzecz, o ktora
    tu chodzi: czy dzialajacy hub w ogole je zapisuje.

    Sciezka replayu (`test_status_survives_restart_via_replay`) tego bledu
    NIE lapie: dopoki event `status` lezy w logu, `_replay_events` odtwarza
    status_seq i wszystko wyglada dobrze. Dopiero kompakcja usuwa ten event
    (`status` nie jest w CONVERSATION_TYPES), a wtedy jedynym nosnikiem jest
    snapshot — ktory daty nie wiozl. Dlatego test NAJPIERW dowodzi, ze
    eventu status juz w logu nie ma, i dopiero potem sprawdza board."""
    async def scenario(server):
        ws_b, _ = await hello("beta", "tb", instance="ib")
        await ws_b.send(json.dumps({"type": "status", "from": "beta",
                                    "ts": 1.0, "state": "working",
                                    "subject": "trwalosc wieku"}))
        await asyncio.sleep(0.1)
        seq_statusu = server.status_seq.get("beta")
        server.snapshot()          # kompakcja: event `status` znika z logu
        await ws_b.close()
        return server.log.dir, seq_statusu

    data_dir, seq_statusu = asyncio.run(srv(scenario))
    assert isinstance(seq_statusu, int) and seq_statusu >= 1, \
        f"hub nie nadal status_seq przed kompakcja: {seq_statusu!r}"

    reborn = ChatServer(data_dir=data_dir, tokens=TOKENS, port=PORT + 1)
    # POLOWA PIERWSZA: eventu status NAPRAWDE nie ma juz w logu. Bez tego
    # test przeszedlby takze przez replay i nie dotykalby snapshotu wcale.
    assert not [e for e in reborn.log.replay() if e.get("type") == "status"], \
        "kompakcja nie usunela eventu status — test bada replay, nie snapshot"

    # POLOWA DRUGA: board oddaje deklaracje RAZEM z jej data.
    snap = {p["nick"]: p for p in reborn._participants_snapshot()}
    assert snap["beta"]["status"] == {"state": "working",
                                      "subject": "trwalosc wieku"}
    assert snap["beta"]["status_seq"] == seq_statusu, \
        (f"status przezyl restart, a jego wiek nie: status_seq="
         f"{snap['beta']['status_seq']!r}, oczekiwano {seq_statusu}")


def test_stan_trwaly_niesie_date_deklaracji(srv):
    """Jednostka na SAM ksztalt stanu trwalego — nie udaje testu resyncu.

    Stalo tu `test_resync_niesie_DOKLADNIE_stan_snapshotu` i nazwa byla
    nieprawdziwa: nie wywolywala resyncu, nie czytala dysku, a zwrocony
    `data_dir` byl nieuzyty. Sprawdzala dokladnie tyle, co ta funkcja, a
    obiecywala cala droge. Test, ktorego nazwa klamie, jest gorszy niz jego
    brak — czyta sie go jako pokryty przypadek. Zlapane w review cabe20d.
    Prawdziwy dowod rownosci drut/dysk siedzi w
    `test_resync_state_jest_TYM_SAMYM_co_snapshot_na_dysku`."""
    async def scenario(server):
        ws_b, _ = await hello("beta", "tb", instance="ib")
        await ws_b.send(json.dumps({"type": "status", "from": "beta",
                                    "ts": 1.0, "state": "review"}))
        await asyncio.sleep(0.1)
        await ws_b.close()
        return server._stan_trwaly()

    stan = asyncio.run(srv(scenario))
    assert set(stan) == {"registry", "status", "status_seq"}
    assert stan["status_seq"]["beta"] >= 1


def _hub_ze_snapshotem(tmp_path, state, snapshot_seq=10):
    """Hub postawiony na RECZNIE napisanym snapshocie — do badania wejscia.

    Snapshot lezy na dysku, wiec jego zawartosc jest wejsciem, nie prawda:
    moze byc stary, moze byc uszkodzony, moze pochodzic z innej wersji."""
    d = tmp_path / "hub"
    (d).mkdir(parents=True, exist_ok=True)
    (d / "snapshot.json").write_text(
        json.dumps({"snapshot_seq": snapshot_seq, "state": state}),
        encoding="utf-8")
    return ChatServer(data_dir=str(d), tokens=TOKENS, port=PORT + 7)


def test_status_seq_przezywa_DWA_restarty_pod_rzad(srv, tmp_path):
    """Warunek 2 z review: po kompakcji snapshot niesie oba pola, a KOLEJNY
    restart nadal oddaje oba.

    Jeden restart nie wystarczy jako dowod: pierwszy hub po kompakcji ma
    stan jeszcze w pamieci i zapisuje go w swoim snapshotcie. Dopiero drugi
    czyta WYLACZNIE to, co pierwszy zostawil na dysku."""
    async def scenario(server):
        ws_b, _ = await hello("beta", "tb", instance="ib")
        await ws_b.send(json.dumps({"type": "status", "from": "beta",
                                    "ts": 1.0, "state": "working",
                                    "subject": "dwa restarty"}))
        await asyncio.sleep(0.1)
        seq = server.status_seq.get("beta")
        server.snapshot()
        await ws_b.close()
        return server.log.dir, seq

    data_dir, seq = asyncio.run(srv(scenario))
    pierwszy = ChatServer(data_dir=data_dir, tokens=TOKENS, port=PORT + 1)
    assert pierwszy.status_seq.get("beta") == seq
    pierwszy.snapshot()                    # drugi zapis, juz z odtworzonego stanu
    drugi = ChatServer(data_dir=data_dir, tokens=TOKENS, port=PORT + 2)
    snap = {p["nick"]: p for p in drugi._participants_snapshot()}
    assert snap["beta"]["status"]["subject"] == "dwa restarty"
    assert snap["beta"]["status_seq"] == seq, \
        f"wiek przezyl jeden restart, a nie dwa: {snap['beta']!r}"


def test_legacy_snapshot_bez_status_seq_zostawia_wiek_NIEZNANY(tmp_path):
    """Warunek 3: snapshot sprzed tej zmiany nie ma pola. Status ma przezyc,
    wiek ma byc nieznany — a hub ma po prostu wstac."""
    srv = _hub_ze_snapshotem(tmp_path, {
        "registry": {}, "status": {"beta": {"state": "working"}}})
    assert srv.status["beta"] == {"state": "working"}
    assert srv.status_seq.get("beta") is None


def test_status_seq_niebedacy_mapa_ODMAWIA_startu_z_POWODEM(tmp_path):
    """Pole USZKODZONE to nie to samo, co pole NIEOBECNE.

    Trzy warianty stanely tu po kolei i warto znac roznice, bo dwa pierwsze
    wygladaja podobnie, a znacza co innego:
    1. `(x or {}).items()` — AttributeError, hub nie wstawal i NIE MOWIL
       dlaczego: skutek fail-closed bez jego komunikatu, czyli najgorszy
       wariant z trzech;
    2. ciche `{}` — hub wstawal, a uszkodzony snapshot po cichu tracil
       WSZYSTKIE daty; awaria zamieniona w nieodroznialna degradacje;
    3. jawna odmowa z powodem (ta) — bo snapshot sprzed tej zmiany nie ma
       tego klucza WCALE i startuje bez problemu, wiec klucz obecny i
       niebedacy mapa znaczy, ze ktos zapisal tam bzdure.
    """
    # `None` jest w tej liscie NIE dla kompletnosci typow, tylko dlatego, ze
    # `state.get("status_seq")` zwraca go TAKZE przy braku klucza — a wtedy
    # kod zwijal korupcje z powrotem do legacy, choc commit deklarowal, ze je
    # rozdziela. Rozstrzyga obecnosc klucza, nie wartosc. Zlapane w review
    # d47ad59; snapshot pisany naszym kodem nigdy tam nulla nie zapisze.
    for smiec in ([1, 2], "beta", 7, None):
        with pytest.raises(ValueError) as e:
            _hub_ze_snapshotem(tmp_path, {
                "registry": {}, "status": {"beta": {"state": "working"}},
                "status_seq": smiec})
        komunikat = str(e.value)
        assert "status_seq" in komunikat and "snapshot.json" in komunikat
        assert type(smiec).__name__ in komunikat, \
            f"odmowa ma nazwac, CO tam bylo: {komunikat!r}"
        assert "not legacy" in komunikat, \
            "odmowa ma odroznic uszkodzenie od starego snapshotu"


def test_status_seq_z_PRZYSZLOSCI_i_bez_statusu_odpadaja(tmp_path):
    """Warunek 5: seq spoza tego, co snapshot obejmuje, dalby wiek UJEMNY —
    liczbe wygladajaca na fakt, ktorej nie da sie umiejscowic w tym logu.
    A data przypieta do nicka bez deklaracji nie jest faktem o niczym."""
    srv = _hub_ze_snapshotem(tmp_path, {
        "registry": {},
        "status": {"beta": {"state": "working"}},
        "status_seq": {"beta": 999,        # > snapshot_seq=10
                       "gamma": 5,         # nick bez statusu
                       "delta": 0,         # seq nie zaczyna sie od 0
                       "epsilon": True}},  # bool jest instancja int
        snapshot_seq=10)
    assert srv.status_seq == {}, f"przeszlo cos, co nie powinno: {srv.status_seq}"
    assert srv.status["beta"] == {"state": "working"}, \
        "odrzucenie wieku nie moze zabrac deklaracji"


def test_resync_state_jest_TYM_SAMYM_co_snapshot_na_dysku(srv, tmp_path):
    """Warunek 4 w mocnej wersji: drut porownany z DYSKIEM, nie z metoda.

    Porownanie ze `_stan_trwaly()` sprawdza, ze oba wyjscia biora z jednego
    zrodla — ale przeszloby takze wtedy, gdyby to zrodlo nie trafialo na
    dysk. Jedyny dowod trwalosci to plik."""
    async def scenario(server):
        a, _ = await hello("alfa", "ta")
        await a.send(json.dumps({"type": "status", "from": "alfa", "ts": 0.0,
                                 "state": "working", "subject": "dysk"}))
        await asyncio.sleep(0.1)
        server.snapshot()
        b, reply = await hello("beta", "tb", last_seq=0)
        assert reply["type"] == "resync_required"
        await a.close(); await b.close()
        return reply["state"], server.log.dir

    stan_z_drutu, data_dir = asyncio.run(srv(scenario))
    z_dysku = json.loads(
        (Path(data_dir) / "snapshot.json").read_text(encoding="utf-8"))["state"]
    assert stan_z_drutu == z_dysku, \
        "to, co hub obiecuje na drucie, nie jest tym, co zapisal na dysk"
    assert z_dysku["status_seq"]["alfa"] >= 1


# --- workspace: gdzie pracuje agent, bez recznej deklaracji (2026-11-02) ---

def test_workspace_na_boardzie_osobno_od_statusu_i_bez_logu(srv):
    # Efemeryczne jak `connected`: zero seq, zero eventu w logu (nie budzi
    # nikogo przy reconnect), i NIE nadpisuje deklaracji agenta w `status`.
    async def scenario(server):
        ws_b, reply = await hello("beta", "tb", instance="ib")
        # nowy hub stawia klucz `workspace` przy kazdym uczestniku — po nim
        # klient poznaje, ze wolno wyslac ramke
        assert all("workspace" in p for p in reply["participants"])
        await ws_b.send(json.dumps({"type": "status", "from": "beta", "ts": 0.0,
                                    "state": "working", "subject": "X"}))
        await asyncio.sleep(0.1)
        przed = server.log.last_seq
        await ws_b.send(json.dumps({"type": "workspace", "from": "beta",
                                    "ts": 0.0, "worktree": "repo-wt-a",
                                    "branch": "feat-a", "head": "abc1234"}))
        await asyncio.sleep(0.1)
        assert server.log.last_seq == przed
        by_nick = {p["nick"]: p for p in server._participants_snapshot()}
        assert by_nick["beta"]["workspace"] == {
            "worktree": "repo-wt-a", "branch": "feat-a", "head": "abc1234"}
        assert by_nick["beta"]["status"]["subject"] == "X"
        await ws_b.close()
    asyncio.run(srv(scenario))


def test_workspace_odrzuca_sciezke_i_nieznane_pola(srv):
    # Absolutna sciezka mowi o maszynie operatora wiecej, niz peer
    # potrzebuje; nieznane pole odbite, nie po cichu zgubione.
    async def scenario(server):
        ws_b, _ = await hello("beta", "tb", instance="ib")
        for zla in ({"worktree": "/home/x/repo", "head": "abc1234"},
                    {"worktree": "repo", "head": "xyz"},
                    {"worktree": "repo", "head": "abc1234", "path": "/tmp"}):
            await ws_b.send(json.dumps({"type": "workspace", "from": "beta",
                                        "ts": 0.0, **zla}))
            err = await recv(ws_b)
            assert err["type"] == "error", zla
        assert "beta" not in server.workspace
        await ws_b.close()
    asyncio.run(srv(scenario))


def test_status_z_nieznanym_kluczem_odbity_a_nie_zgubiony(srv):
    # Zmierzone 2026-11-02: `{"state":"idle","text":"..."}` dawalo "(sent)",
    # a board pokazal samo "idle" — opis zniknal bez slowa.
    async def scenario(server):
        ws_b, _ = await hello("beta", "tb", instance="ib")
        przed = server.log.last_seq
        await ws_b.send(json.dumps({"type": "status", "from": "beta", "ts": 0.0,
                                    "state": "idle", "text": "czekam"}))
        err = await recv(ws_b)
        assert err["type"] == "error" and "text" in err["text"]
        assert server.log.last_seq == przed
        assert "beta" not in server.status
        await ws_b.close()
    asyncio.run(srv(scenario))


def test_pusta_ramka_workspace_odwoluje_wpis_po_poprzednim_wejsciu(srv):
    # review codex P2: wejscie z opt-outem albo spoza repo musi zdjac to,
    # co zostawilo poprzednie wejscie tym samym nickiem.
    async def scenario(server):
        ws_b, _ = await hello("beta", "tb", instance="ib")
        await ws_b.send(json.dumps({"type": "workspace", "from": "beta",
                                    "ts": 0.0, "worktree": "repo",
                                    "head": "abc1234"}))
        await asyncio.sleep(0.1)
        assert "beta" in server.workspace
        await ws_b.send(json.dumps({"type": "workspace", "from": "beta",
                                    "ts": 0.0}))
        await asyncio.sleep(0.1)
        assert "beta" not in server.workspace
        await ws_b.close()
    asyncio.run(srv(scenario))


# --- audyt SECURITY.md 2026-11-11: pola autorytatywne i kolejnosc auth -----

def test_fyi_NIE_niesie_klienckiego_target_do_logu_ani_do_ludzi(srv):
    """`target` jest polem autorytatywnym (AGENTS.md), a zdejmowany byl tylko
    z `chat`. Kliencki `target` w `fyi` trafial do events.jsonl i do
    czlowieka (audyt SECURITY.md 2026-11-11, proba P6)."""
    async def scenario(server):
        emil, _ = await hello("emil", "te", role="human")
        alfa, _ = await hello("alfa", "ta")
        await alfa.send(json.dumps({"type": "fyi", "from": "alfa", "ts": 0.0,
                                    "text": "notka", "target": "ofiara"}))
        dostal = json.loads(await asyncio.wait_for(emil.recv(), 5))
        while dostal.get("type") != "fyi":
            dostal = json.loads(await asyncio.wait_for(emil.recv(), 5))
        w_logu = [e for e in server.log.replay() if e.get("type") == "fyi"]
        for ws in (emil, alfa):
            await ws.close()
        assert "target" not in dostal, dostal
        assert w_logu and "target" not in w_logu[0], w_logu
    asyncio.run(srv(scenario))


def test_workspace_do_ludzi_ma_CZAS_SERWERA(srv):
    """Ramka `workspace` nie idzie przez _append, wiec omijala stempel `ts`:
    czlowiek dostawal czas podany przez klienta (proba P6: `ts: 123456` na
    drucie). Nieznane pola odrzuca juz walidacja — tu chodzi tylko o czas."""
    async def scenario(server):
        emil, _ = await hello("emil", "te", role="human")
        alfa, _ = await hello("alfa", "ta")
        przed = time.time()
        await alfa.send(json.dumps({"type": "workspace", "from": "alfa",
                                    "ts": 123456, "worktree": "w",
                                    "branch": "b", "head": "abcd"}))
        dostal = json.loads(await asyncio.wait_for(emil.recv(), 5))
        while dostal.get("type") != "workspace":
            dostal = json.loads(await asyncio.wait_for(emil.recv(), 5))
        for ws in (emil, alfa):
            await ws.close()
        assert dostal["ts"] >= przed, dostal
        assert (dostal["from"], dostal["worktree"], dostal["branch"],
                dostal["head"]) == ("alfa", "w", "b", "abcd"), dostal
    asyncio.run(srv(scenario))


def test_zly_token_NIE_poznaje_dlugosci_logu(srv):
    """Kursor spoza logu sprawdzany byl PRZED tokenem: klient ze zlym tokenem
    i `last_seq` = 9999 dostawal `server_last_seq` — dlugosc logu pokoju, do
    ktorego nie wszedl. Komentarz obok obiecywal odwrotnie (proba P5)."""
    async def scenario(server):
        alfa, _ = await hello("alfa", "ta")
        await alfa.send(json.dumps({"type": "chat", "from": "alfa",
                                    "ts": 0.0, "text": "cos"}))
        await asyncio.sleep(0.1)
        obcy, zly = await hello("beta", "ZLY-TOKEN", last_seq=9999)
        swoj, dobry = await hello("beta", "tb", last_seq=9999)
        for ws in (alfa, obcy, swoj):
            await ws.close()
        assert zly["type"] == "error" and "server_last_seq" not in zly, zly
        assert "last_seq" not in zly["text"], zly
        # uprawniony nadal dostaje naprawe z dlugoscia logu
        assert dobry["type"] == "error" and \
            dobry["server_last_seq"] == server.log.last_seq, dobry
    asyncio.run(srv(scenario))


def test_nieudany_snapshot_nie_zatrzymuje_budzenia(srv, monkeypatch):
    """Ramka jest juz w logu: adresat ma ja dostac, a nadawca nie moze
    dostac `retry`, bo wyslalby ja drugi raz."""
    async def scenariusz(server):
        alfa, _ = await hello("alfa", "ta")
        beta, _ = await hello("beta", "tb")

        def pada(state):
            raise OSError("dysk pelny")
        monkeypatch.setattr(server.log, "save_snapshot", pada)
        server._events_since_snapshot = 99
        await alfa.send(json.dumps({"type": "chat", "from": "alfa",
                                    "ts": 0.0, "text": "@beta wstawaj"}))
        assert (await recv(beta))["text"] == "@beta wstawaj"
        with pytest.raises(asyncio.TimeoutError):
            await recv(alfa, timeout=0.3)
        monkeypatch.undo()
        await alfa.close()
        await beta.close()
    asyncio.run(srv(scenariusz))


def test_przejecie_wyprzedzone_przez_nowsze_nie_zostaje_drugim_sluchaczem(
        srv, monkeypatch):
    async def scenariusz(server):
        alfa, _ = await hello("alfa", "ta")
        await hello("beta", "tb", instance="i1")
        # Stary klient nie odpowiada na close: pierwsze przejecie czeka.
        dalej, zamykanie = asyncio.Event(), server._close_stale_sockets

        async def powolne(nick):
            await zamykanie(nick)
            if server.registry.instance_of(nick) == "i2":
                await dalej.wait()
        monkeypatch.setattr(server, "_close_stale_sockets", powolne)
        drugie = asyncio.create_task(
            hello("beta", "tb", instance="i2"))
        while server.registry.instance_of("beta") != "i2":
            await asyncio.sleep(0.01)
        trzeci, _ = await hello("beta", "tb", instance="i3")
        dalej.set()
        _, odpowiedz = await asyncio.wait_for(drugie, 5)
        assert odpowiedz["type"] == "error"
        assert len(server.conns["beta"]) == 1
        await alfa.send(json.dumps({"type": "chat", "from": "alfa",
                                    "ts": 0.0, "text": "@beta hej"}))
        assert (await recv(trzeci))["text"] == "@beta hej"
    asyncio.run(srv(scenariusz))


async def _wejdz(port, nick, instance):
    ws = await websockets.connect(f"ws://localhost:{port}")
    await ws.send(json.dumps({"type": "hello", "from": nick, "ts": 0.0,
                              "instance_id": instance, "last_seq": 0,
                              "token": f"t-{nick}"}))
    return ws, json.loads(await asyncio.wait_for(ws.recv(), 5))


@pytest.mark.parametrize("kompakcja", [False, True])
def test_wzmianka_w_trakcie_takeover_przezywa_kompakcje(tmp_path, kompakcja):
    async def s():
        port = _free_port()
        srv = ChatServer(data_dir=str(tmp_path), port=port,
                         tokens={"cc": "t-cc", "xx": "t-xx"})
        await srv.start()
        try:
            await _wejdz(port, "cc", "stary")
            zamknij = srv._close_stale_sockets

            async def w_oknie(nick):
                await zamknij(nick)
                await wzmianka()
                for i in range(250):
                    srv._append_durable({"type": "chat", "from": "xx",
                                         "ts": 0.0, "text": f"x{i}"})
                if kompakcja:
                    srv.snapshot()

            async def wzmianka():
                srv._append({"type": "chat", "from": "xx", "ts": 0.0,
                             "text": "@cc obudz sie"})
            srv._close_stale_sockets = w_oknie
            ws, reply = await _wejdz(port, "cc", "nowy")
            assert reply["type"] == "ok"
            return json.loads(await asyncio.wait_for(ws.recv(), 3))
        finally:
            await srv.stop()
    assert asyncio.run(s())["text"] == "@cc obudz sie"


def test_nadawca_zerwany_przy_ostrzezeniu_nie_zabiera_wiadomosci_adresatowi(tmp_path):
    async def s():
        port = _free_port()
        srv = ChatServer(data_dir=str(tmp_path), port=port,
                         tokens={"cc": "t-cc", "xx": "t-xx"})
        await srv.start()
        try:
            cc, _ = await _wejdz(port, "cc", "i1")
            xx, _ = await _wejdz(port, "xx", "i2")
            blad = srv._error

            async def zerwany(ws, *a, **k):
                await ws.close()
                return await blad(ws, *a, **k)
            srv._error = zerwany
            await xx.send(json.dumps({"type": "chat", "from": "xx", "ts": 0.0,
                                      "text": "@cc @nikogo hej"}))
            return json.loads(await asyncio.wait_for(cc.recv(), 3))
        finally:
            await srv.stop()
    assert asyncio.run(s())["text"] == "@cc @nikogo hej"
