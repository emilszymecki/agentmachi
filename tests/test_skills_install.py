"""Instalator skilli — bez niego `pip install agentmachi` daje CLI bez
sciezki wejscia dla agenta, wiec produkt nie dziala bez klonu repo."""

from pathlib import Path

import pytest

from agentmachi import skills_install


def test_zrodlo_wskazuje_na_skille_w_pakiecie():
    zrodlo = skills_install.zrodlo("claude")
    assert zrodlo.is_dir()
    assert (zrodlo / "agentmachi-join" / "SKILL.md").is_file()


def test_zainstaluj_kopiuje_oba_skille(tmp_path):
    cel = tmp_path / "skills"
    zainstalowane = skills_install.zainstaluj("claude", cel)
    assert sorted(zainstalowane) == ["agentmachi", "agentmachi-join"]
    assert (cel / "agentmachi-join" / "SKILL.md").is_file()
    assert (cel / "agentmachi-join" / "scripts" / "integrate_project.py").is_file()


def test_zainstaluj_nie_nadpisuje_bez_zgody(tmp_path):
    cel = tmp_path / "skills"
    skills_install.zainstaluj("claude", cel)
    (cel / "agentmachi-join" / "SKILL.md").write_text("moja wersja")

    zainstalowane = skills_install.zainstaluj("claude", cel)

    assert zainstalowane == []
    assert (cel / "agentmachi-join" / "SKILL.md").read_text() == "moja wersja"


def test_zainstaluj_nadpisuje_gdy_poproszono(tmp_path):
    cel = tmp_path / "skills"
    skills_install.zainstaluj("claude", cel)
    (cel / "agentmachi-join" / "SKILL.md").write_text("moja wersja")

    zainstalowane = skills_install.zainstaluj("claude", cel, nadpisz=True)

    assert "agentmachi-join" in zainstalowane
    assert (cel / "agentmachi-join" / "SKILL.md").read_text() != "moja wersja"


def test_nieznany_harness_odrzucony(tmp_path):
    with pytest.raises(ValueError):
        skills_install.zainstaluj("emacs", tmp_path)


def test_symlink_w_celu_nie_jest_po_cichu_zastepowany(tmp_path):
    """Kto pracuje NAD agentmachi, ma symlink do repo. Instalator nie ma
    prawa podmienic go na kopie bez `nadpisz` — inaczej edycje w repo
    przestaja dzialac, a czlowiek nie dostaje o tym slowa."""
    cel = tmp_path / "skills"
    cel.mkdir()
    repo = tmp_path / "repo-skill"
    repo.mkdir()
    (cel / "agentmachi-join").symlink_to(repo, target_is_directory=True)

    zainstalowane = skills_install.zainstaluj("claude", cel)

    assert "agentmachi-join" not in zainstalowane
    assert (cel / "agentmachi-join").is_symlink()


def test_cli_install_skills_do_wskazanego_katalogu(tmp_path, capsys):
    from agentmachi import cli

    rc = cli.main(
        ["install-skills", "--harness", "claude", "--dest", str(tmp_path / "s")]
    )

    assert rc == 0
    assert (tmp_path / "s" / "agentmachi-join" / "SKILL.md").is_file()
    assert "agentmachi-join" in capsys.readouterr().out


def test_cli_nazywa_kopie_ktora_rozni_sie_od_paczki(tmp_path, capsys):
    """`nothing new` bylo zdaniem FALSZYWYM na nieaktualnej kopii.

    2026-09-03: zainstalowany `agentmachi-join` byl starszy o 11 dni od
    paczki, dzisiejsza poprawka nie doszla do nikogo, a `install-skills`
    drukowalo `nothing new` — czyli potwierdzalo, ze nie ma czego
    instalowac. Agent moglby zrobic `diff -r`, ale nie zrobi, bo CLI
    wlasnie mu powiedzialo, ze nie ma po co.
    """
    from agentmachi import cli

    cel = tmp_path / "s"
    skills_install.zainstaluj("claude", cel)
    (cel / "agentmachi-join" / "SKILL.md").write_text("wersja sprzed 11 dni")

    rc = cli.main(["install-skills", "--harness", "claude", "--dest", str(cel)])
    out = capsys.readouterr().out

    assert rc == 0
    assert "OUT OF DATE" in out
    assert "agentmachi-join" in out


def test_cli_nie_zglasza_roznicy_gdy_kopia_jest_ta_sama(tmp_path, capsys):
    """Falsyfikacja w druga strone: swiezo zainstalowana kopia NIE moze
    byc zglaszana jako rozna, inaczej ostrzezenie jest szumem."""
    from agentmachi import cli

    cel = tmp_path / "s"
    skills_install.zainstaluj("claude", cel)

    rc = cli.main(["install-skills", "--harness", "claude", "--dest", str(cel)])
    out = capsys.readouterr().out

    assert rc == 0
    assert "OUT OF DATE" not in out


def test_symlink_nie_jest_zglaszany_jako_rozny(tmp_path):
    """Kto pracuje NAD agentmachi, podpina katalog repo — to JEGO drzewo
    jest zywym zrodlem, nie paczka. Zglaszanie tego jako 'nieaktualne'
    byloby ostrzeganiem przed poprawna konfiguracja."""
    cel = tmp_path / "skills"
    cel.mkdir()
    repo = tmp_path / "repo-skill"
    repo.mkdir()
    (repo / "SKILL.md").write_text("zupelnie inna tresc")
    (cel / "agentmachi-join").symlink_to(repo, target_is_directory=True)

    assert "agentmachi-join" not in skills_install.rozne_od_pakietu("claude", cel)


def test_dwa_harnessy_do_jednego_dest_nie_klamia_o_nieaktualnosci(tmp_path, capsys):
    """`--harness all` jest DOMYSLNE, wiec samo `--dest X` wsadza oba
    harnessy w jeden katalog: claude wchodzi, codex zastaje zajete.

    Porownanie paczki codeksa z kopia claude'a mierzy wtedy roznice MIEDZY
    HARNESSAMI, nie nieaktualnosc — a `OUT OF DATE` bylby falszem trwalym,
    bo `--force` go nie naprawia, tylko odwraca, kto jest w katalogu.
    Kolizja katalogu jest starsza od tego komunikatu (codex nigdy sie tam
    nie instalowal, po cichu); nowe jest wylacznie to, ze mowimy o niej
    zamiast zglaszac nieistniejaca nieaktualnosc.
    """
    from agentmachi import cli

    cel = tmp_path / "wspolny"

    rc = cli.main(["install-skills", "--dest", str(cel)])
    out = capsys.readouterr().out

    assert rc == 0
    assert "OUT OF DATE" not in out
    assert "COLLISION" in out
    assert "codex" in out


def test_kolizja_katalogu_nie_narasta_przy_powtorzeniu(tmp_path, capsys):
    """Trzy wywolania pod rzad daja ten sam stan: zadnego OUT OF DATE,
    zadnego ping-ponga miedzy harnessami."""
    from agentmachi import cli

    cel = tmp_path / "wspolny"
    for _ in range(3):
        assert cli.main(["install-skills", "--dest", str(cel)]) == 0
    out = capsys.readouterr().out

    assert "OUT OF DATE" not in out


def test_kolizja_jest_nazwana_takze_z_force(tmp_path, capsys):
    """Gałąź `--force` była CICHO destrukcyjna i mój pierwszy fiks jej nie
    ruszył — zmierzył to `agent4`, weryfikując `c4db1ea`.

    Bez `--force` drugi harness jest pomijany. Z `--force` NADPISUJE skille
    pierwszego, a `rozne_od_pakietu` liczone po jego instalacji zwraca `[]`,
    więc CLI kończyło na `done`: katalog claude'a trzymał skille codeksa,
    bez jednego słowa. To gorsza połowa tej samej wady — użytkownik dostaje
    potwierdzenie sukcesu zamiast ostrzeżenia.
    """
    from agentmachi import cli

    cel = tmp_path / "wspolny"

    rc = cli.main(["install-skills", "--dest", str(cel), "--force"])
    out = capsys.readouterr().out

    assert rc == 0
    assert "COLLISION" in out
    # Sedno: uzytkownik ma sie dowiedziec, ze w katalogu leza teraz CUDZE
    # skille, a nie tylko ze cos sie wydarzylo.
    assert "now holds the codex skills" in out


def test_kolizja_z_force_nie_konczy_sie_samym_done(tmp_path, capsys):
    """Falsyfikacja w drugą stronę: pojedynczy harness z `--force` NIE MOŻE
    dostać ostrzeżenia o kolizji — inaczej wyciszyliśmy jedno kłamstwo,
    produkując drugie."""
    from agentmachi import cli

    cel = tmp_path / "tylko-claude"

    rc = cli.main(
        ["install-skills", "--harness", "claude", "--dest", str(cel), "--force"]
    )
    out = capsys.readouterr().out

    assert rc == 0
    assert "COLLISION" not in out


def _listen_przez_cli(monkeypatch, tmp_path):
    """`agentmachi listen` przez cmd_listen, z hubem zastapionym atrapa.

    Przez CLI, nie przez helper: test wolajacy `_ostrzez_o_starych_skillach`
    wprost zostawal zielony po usunieciu wywolania z cmd_listen (weryfikacja
    7d92bd7, 2026-11-02) — nazwa mowila "listen", test listen nie dotykal."""
    import types
    from agentmachi import cli

    async def listen(*_a, **_k):
        return None

    atrapa = types.SimpleNamespace(listen=listen,
                                   ListenerLockHeld=type("L", (Exception,), {}))
    monkeypatch.setattr(cli, "_import_send", lambda: atrapa)
    monkeypatch.setenv("AGENTMACHI_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("CHAT_URL", "ws://localhost:1")
    # `_agent_env` pisze CHAT_NICK/CHAT_TOKEN wprost do os.environ; setenv
    # PRZED wywolaniem = monkeypatch przywroci je po tescie (bez tego
    # CHAT_NICK=beta przeciekal do kolejnych testow i ich podprocesow).
    monkeypatch.setenv("CHAT_NICK", "beta")
    monkeypatch.setenv("CHAT_TOKEN", "")
    return cli.main(["listen", "--nick", "beta"])


def _stary_claude_i_stary_codex(tmp_path, monkeypatch):
    stary = tmp_path / "claude"
    skills_install.zainstaluj("claude", stary)
    (stary / "agentmachi-join" / "SKILL.md").write_text("stara wersja\n")
    codex = tmp_path / "codex"
    skills_install.zainstaluj("codex", codex)
    monkeypatch.setattr(skills_install, "HARNESSY",
                        {"claude": stary, "codex": codex})
    return stary, codex


def test_listen_OSTRZEGA_gdy_zainstalowany_skill_jest_stary(tmp_path,
                                                           monkeypatch,
                                                           capsys):
    """Poprawka skilla w repo nie dociera do agenta, ktory je stara kopie
    — a nikt tego nie widzi. Zmierzone dwa razy: E1 seq 292 ("Dzisiejsza
    lata NIE DOCIERA DO NIKOGO") i 2026-11-02 (~/.claude/skills rozjechane
    z paczka o SKILL.md, wake_filter i claude-code.md). `install-skills`
    to wykrywa, ale nikt go nie odpala, kiedy sadzi, ze wszystko gra.
    `listen` przechodzi kazdy agent — tam ostrzezenie trafi zawsze."""
    monkeypatch.delenv("CLAUDECODE", raising=False)
    stary, _ = _stary_claude_i_stary_codex(tmp_path, monkeypatch)

    assert _listen_przez_cli(monkeypatch, tmp_path) == 0
    err = capsys.readouterr().err
    assert err.startswith("[warning]"), "wake_filter budzi na [warning]"
    assert "agentmachi-join" in err and "--harness claude --force" in err
    assert "--harness codex" not in err, "zgodna kopia nie ma prawa halasowac"

    skills_install.zainstaluj("claude", stary, nadpisz=True)
    assert _listen_przez_cli(monkeypatch, tmp_path) == 0
    assert "[warning]" not in capsys.readouterr().err


def test_pod_claude_code_listen_NIE_ostrzega_o_skillu_codexa(tmp_path,
                                                             monkeypatch,
                                                             capsys):
    """Stara kopia skilla Codexa budzila agenta Claude'a pod `--wake`
    i kazala mu `install-skills --harness codex --force` — nadpisac cudzy
    katalog (weryfikacja 7d92bd7, 2026-11-02). Pod `CLAUDECODE=1` liczy
    sie tylko skill Claude'a.

    GRANICA, swiadoma: Codex nie ma zmierzonego sygnalu srodowiska, wiec
    poza Claude Code ostrzezenie dalej mowi o obu (test wyzej). Codex
    odpalony Z Claude Code dziedziczy `CLAUDECODE=1` i o wlasnym starym
    skillu sie stad nie dowie."""
    _, codex = _stary_claude_i_stary_codex(tmp_path, monkeypatch)
    (codex / "agentmachi-join" / "SKILL.md").write_text("stara wersja\n")
    skills_install.zainstaluj("claude", tmp_path / "claude", nadpisz=True)
    monkeypatch.setenv("CLAUDECODE", "1")

    assert _listen_przez_cli(monkeypatch, tmp_path) == 0
    assert "[warning]" not in capsys.readouterr().err

    monkeypatch.delenv("CLAUDECODE")
    assert _listen_przez_cli(monkeypatch, tmp_path) == 0
    assert "--harness codex --force" in capsys.readouterr().err, \
        "poza Claude Code stary skill Codexa ma byc zgloszony jak dotad"


def test_nadpisanie_przez_link_do_zrodla_nie_kasuje_zrodla(tmp_path, monkeypatch):
    skille = tmp_path / "skills"
    (skille / "claude" / "s1").mkdir(parents=True)
    (skille / "claude" / "s1" / "SKILL.md").write_text("moje")
    monkeypatch.setattr(skills_install, "zrodlo", lambda h: skille / h)
    link = tmp_path / "link"
    link.symlink_to(skille / "claude")
    assert skills_install.zainstaluj("claude", link, nadpisz=True) == []
    assert (skille / "claude" / "s1" / "SKILL.md").read_text() == "moje"
