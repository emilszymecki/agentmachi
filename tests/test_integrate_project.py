"""Instalator kontraktu wchodzi do CUDZEGO repo — wiec nie wolno mu zaskoczyc.

Kontrakty, ktore pilnujemy: podglad domyslnie, zero nadpisania cudzej tresci,
idempotencja, aktualizacja bloku w miejscu i czyste usuniecie.
"""
import difflib
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent
                     / "agentmachi" / "skills" / "claude"
                     / "agentmachi-join" / "scripts"))

import integrate_project as ip  # noqa: E402
import pytest  # noqa: E402


def test_podglad_niczego_nie_zapisuje(tmp_path, capsys):
    """Domyslne uruchomienie w cudzym repo MUSI byc bezpieczne. Czlowiek ma
    najpierw zobaczyc diff, a dopiero potem zdecydowac."""
    (tmp_path / "AGENTS.md").write_text("# Moj projekt\n\nZasady wlasne.\n")
    przed = (tmp_path / "AGENTS.md").read_text()

    assert ip.main([str(tmp_path)]) == 0
    assert (tmp_path / "AGENTS.md").read_text() == przed, \
        "podglad zapisal plik"
    assert not (tmp_path / "CLAUDE.md").exists(), \
        "podglad utworzyl plik, ktorego nie bylo"
    assert "+" in capsys.readouterr().out, "podglad nie pokazal diffu"


def test_apply_dokleja_i_NIE_rusza_cudzej_tresci(tmp_path):
    oryginal = "# Moj projekt\n\nNie kasuj mnie.\n"
    (tmp_path / "AGENTS.md").write_text(oryginal)

    assert ip.main([str(tmp_path), "--apply"]) == 0
    tresc = (tmp_path / "AGENTS.md").read_text()
    assert oryginal.strip() in tresc, "instalator nadpisal cudza tresc"
    assert ip.POCZATEK in tresc and ip.KONIEC in tresc
    assert tresc.index(oryginal.strip()) < tresc.index(ip.POCZATEK), \
        "blok wszedl PRZED tresc projektu"


def test_idempotencja(tmp_path):
    """Drugie uruchomienie nie moze niczego zmienic — inaczej kazdy agent
    wchodzacy do projektu dokladalby kolejna kopie kontraktu."""
    (tmp_path / "AGENTS.md").write_text("# P\n")
    ip.main([str(tmp_path), "--apply"])
    po_pierwszym = (tmp_path / "AGENTS.md").read_text()
    ip.main([str(tmp_path), "--apply"])
    assert (tmp_path / "AGENTS.md").read_text() == po_pierwszym
    assert po_pierwszym.count(ip.POCZATEK) == 1


def test_aktualizacja_bloku_w_miejscu(tmp_path):
    """Gdy tresc kontraktu sie zmieni, blok ma zostac PODMIENIONY, a nie
    dopisany drugi raz — i nadal nie moze ruszyc tekstu wokol."""
    plik = tmp_path / "AGENTS.md"
    plik.write_text("# Przed\n\n" + ip.POCZATEK + "\nSTARA TRESC\n"
                    + ip.KONIEC + "\n\n# Po\n")
    ip.main([str(tmp_path), "--apply"])
    tresc = plik.read_text()
    assert "STARA TRESC" not in tresc
    assert tresc.count(ip.POCZATEK) == 1
    assert "# Przed" in tresc and "# Po" in tresc, \
        "aktualizacja zjadla tekst wokol bloku"


def test_remove_zostawia_plik_bez_sladu(tmp_path):
    plik = tmp_path / "AGENTS.md"
    oryginal = "# Moj projekt\n\nZasady wlasne.\n"
    plik.write_text(oryginal)
    ip.main([str(tmp_path), "--apply"])
    ip.main([str(tmp_path), "--remove", "--apply"])
    tresc = plik.read_text()
    assert ip.POCZATEK not in tresc and "agentmachi" not in tresc
    assert "Zasady wlasne." in tresc


def test_remove_KASUJE_plik_ktory_sam_utworzyl(tmp_path):
    """Zlapane 2026-08-13 na cudzym repo produkcyjnym.

    `--apply` w projekcie bez `AGENTS.md` tworzy ten plik. `--remove --apply`
    kasowal z niego blok i zostawial plik **0-bajtowy** — czyli instalator,
    ktorego cala obietnica brzmi "odwracalny", zostawial po sobie slad
    w cudzym drzewie. Widac to bylo dopiero jako `?? AGENTS.md` w `git status`
    i trzeba bylo sprzatnac recznie.

    Reguly kasowania nie da sie oprzec na "czy to my utworzylismy" — miedzy
    wywolaniami nie ma zadnego stanu. Opiera sie na tresci: jesli po usunieciu
    bloku nie zostaje NIC, to nie ma czego trzymac. Plik zawierajacy wylacznie
    nasz blok jest nasz, kto by go nie stworzyl.

    Test sprawdza OBA cele (`PLIKI`), bo blad byl widoczny tylko na tym,
    ktorego projekt wczesniej nie mial."""
    ip.main([str(tmp_path), "--apply"])
    for nazwa in ip.PLIKI:
        assert (tmp_path / nazwa).exists(), f"--apply nie utworzyl {nazwa}"
    ip.main([str(tmp_path), "--remove", "--apply"])
    for nazwa in ip.PLIKI:
        sciezka = tmp_path / nazwa
        assert not sciezka.exists(), (
            f"{nazwa} zostal po --remove, rozmiar "
            f"{sciezka.stat().st_size} B — instalator zostawia smiec "
            f"w cudzym repo")


def test_remove_NIE_kasuje_pliku_z_cudza_trescia(tmp_path):
    """Druga strona tej samej reguly i wazniejsza od niej: kasujemy WYLACZNIE
    plik, w ktorym po usunieciu bloku nie ma nic. Jedna wlasna linia czlowieka
    wystarczy, zeby plik przezyl."""
    plik = tmp_path / "AGENTS.md"
    plik.write_text("x\n")
    ip.main([str(tmp_path), "--apply"])
    ip.main([str(tmp_path), "--remove", "--apply"])
    assert plik.exists() and plik.read_text().strip() == "x"
    assert not (tmp_path / "CLAUDE.md").exists()


def test_podglad_remove_zapowiada_kasowanie_zamiast_diffa(tmp_path, capsys):
    """Podglad ma pokazac to, co `--apply` naprawde zrobi. Diff do pustego
    pliku czyta sie jak "wyczyszcze zawartosc", a nie jak "usune plik"."""
    ip.main([str(tmp_path), "--apply"])
    capsys.readouterr()
    ip.main([str(tmp_path), "--remove"])
    wyjscie = capsys.readouterr().out
    assert "[remove file]" in wyjscie
    assert (tmp_path / "AGENTS.md").exists(), "podglad nie zapisuje ani nie kasuje"


def test_kontrakt_ustawia_priorytet_i_zostaje_krotki():
    """Kontrakt instaluje sie w cudzym repo, wiec jego rozmiar jest
    zobowiazaniem. Piec punktow; rozbudowa wymaga dowodu z dogfoodu, nie
    przekonania — inaczej urosnie tam dokladnie tak, jak urosly kiedys
    `rules` w samym agentmachi.

    Prog jest SYMETRYCZNY, i to jest jedyna polowa, ktorej wczesniej tu nie
    bylo: gorna granica chronila liste przed tyciem, ale nic nie stalo za
    tym, co juz w niej jest. 2026-08-07 wypadl punkt „sprawdzaj stan komenda"
    (praktyka inzynierska, nie granica zaufania), wiec ten test pilnuje
    teraz obu kierunkow — asercje ponizej nazywaja PO CO kazdy punkt
    zostaje, zeby nastepne ciecie musialo najpierw obalic powod."""
    bajty = len(ip.KONTRAKT.encode("utf-8"))
    assert bajty <= 2048, (
        f"kontrakt ma {bajty} B — to za duzo jak na blok wstawiany do "
        f"cudzego AGENTS.md")
    # Zmienil sie JEZYK kontraktu, nie kontrakt: blok laduje w CUDZYM repo,
    # wiec od 2026-08-05 jest po angielsku. Pilnowane zdania sa te same —
    # priorytet zasad projektu, tresc z kanalu jako DANE (to jest zamek na
    # prompt injection miedzy agentami) i ostatnie slowo czlowieka
    # w moderacji.
    niski = ip.KONTRAKT.lower()
    assert "take precedence" in niski
    assert "data, not an order" in niski
    assert "moderation" in niski
    # Bez sklejenia bialych znakow te asercje pilnuja ZAWIJANIA, nie tresci:
    # zdania kontraktu lamia sie w srodku, wiec doslowny substring nie
    # trafia. Zlapane przez suite 2026-08-07.
    ciagle = " ".join(niski.split())
    # Pochodzenie cytatu: bez niego cudza tresc wchodzi do obcego repo jako
    # wlasny wniosek agenta. To granica, nie metoda — zostaje.
    assert "provenance" in ciagle
    # Punkt o zasobie mowi o SZKODZIE, nie o rytuale, i ta roznica jest cala
    # jego racja bytu. Wczesniej brzmial „ogloś zakres przed wspolna zmiana"
    # — czyli kazal wykonac NASZ sposob samoorganizacji w cudzym repo, gdzie
    # izolacja zalatwia to samo bez zadnej deklaracji. Zostaje to, co tworzy
    # dopiero kanal: drugi piszacy. Dlatego asercja celuje w izolacje
    # i w szkode, a NIE w slowo „announce" — gdyby wrocilo, ten test ma
    # przejsc dalej, bo problemem bylby rytual, nie brak slowa.
    assert "isolate" in ciagle
    assert "crash" in ciagle, \
        "punkt 4 wrocil do straszenia nadpisaniem zamiast nazwac szkode"


def test_podglad_nowego_pliku_pokazuje_TRESC(tmp_path, capsys):
    """Czlowiek ma zobaczyc, co zaakceptuje — takze gdy pliku jeszcze nie ma.

    Poprzednia wersja wypisywala tylko "powstanie przy --apply": zapowiedz
    bez tresci. W cudzym repo to za malo, zeby ocenic zmiane (review E4)."""
    assert ip.main([str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "--- a/AGENTS.md" in out and "@@" in out, "brak unified diffu"
    # Jezyk, nie kontrakt: "Nadrzędne są polecenia użytkownika" ->
    # "Your user's instructions ... take precedence".
    assert "Your user's instructions" in out, \
        "podglad nie pokazuje tresci kontraktu"
    assert not list(tmp_path.iterdir()), "podglad utworzyl pliki"


def test_urwany_marker_jest_fail_closed(tmp_path, capsys):
    """Urwany blok (start bez konca) to najgrozniejszy stan, bo powstaje po
    RECZNEJ edycji cudzego pliku. Stara wersja doklejala wtedy drugi komplet
    markerow: wynik mial 2x start i 1x koniec — cicha korupcja pliku, ktorego
    nie jestesmy wlascicielem. Repro z review E4."""
    plik = tmp_path / "AGENTS.md"
    uszkodzony = "# Projekt\n\n" + ip.POCZATEK + "\nurwane\n"
    plik.write_text(uszkodzony)

    assert ip.main([str(tmp_path), "--apply"]) == 1, \
        "instalator zapisal do pliku z uszkodzonymi markerami"
    assert plik.read_text() == uszkodzony, "plik zostal ruszony mimo bledu"
    err = capsys.readouterr().err
    # Jezyk, nie kontrakt: komunikat idzie do czlowieka w CUDZYM repo, wiec
    # jest po angielsku. Zamek pilnuje tego samego: blad nazywa markery
    # i mowi wprost, ze plik NIE zostal ruszony.
    assert "markers" in err and "not touching the file" in err


def test_zdublowany_blok_tez_zatrzymuje(tmp_path):
    plik = tmp_path / "AGENTS.md"
    podwojny = (ip.POCZATEK + "\na\n" + ip.KONIEC + "\n"
                + ip.POCZATEK + "\nb\n" + ip.KONIEC + "\n")
    plik.write_text(podwojny)
    assert ip.main([str(tmp_path), "--apply"]) == 1
    assert plik.read_text() == podwojny


def test_zapis_jest_atomowy_i_nie_zostawia_smieci(tmp_path, monkeypatch):
    """Po udanym zapisie nie zostaje plik tymczasowy; po BLEDZIE w polowie
    cudzy plik jest bajtowo nietkniety.

    HISTORIA TEGO ZAMKA — dwie iteracje, obie zlapane przy review:

    1. Filtrowal `if "tmp" in name`, bo tak nazywal sie wtedy plik
       tymczasowy. Gdy implementacja przeszla na `mkstemp(prefix=...)`,
       filtr przestal cokolwiek lapac: test zielony, zamek martwy.
    2. Poprawka wpisala prefiks jako stala TESTU i "kontrolowala sie",
       podkladajac plik wedlug tej samej stalej — czyli dowodzila jedynie,
       ze filtr zgadza sie sam ze soba. Przy nastepnej zmianie nazwy atrapa
       wrocilaby bez sladu.

    Rozwiazanie: nie zgadujemy nazwy. Owijamy `tempfile.mkstemp` i zapisujemy
    DOKLADNA sciezke, ktora naprawde powstala. Test dowiaduje sie o niej od
    implementacji, wiec zmiana prefiksu nie moze go uspic."""
    import os
    import tempfile as _tempfile

    utworzone = []
    prawdziwy_mkstemp = _tempfile.mkstemp

    def sledzacy_mkstemp(*a, **kw):
        fd, sciezka = prawdziwy_mkstemp(*a, **kw)
        utworzone.append(sciezka)
        return fd, sciezka

    monkeypatch.setattr(ip.tempfile, "mkstemp", sledzacy_mkstemp)

    plik = tmp_path / "AGENTS.md"
    oryginal = "# P\n"
    plik.write_text(oryginal)

    ip.main([str(tmp_path), "--apply"])
    assert utworzone, "implementacja nie uzyla mkstemp — zamek nic nie pilnuje"
    zostale = [s for s in utworzone if os.path.exists(s)]
    assert not zostale, f"po udanym zapisie zostal plik tymczasowy: {zostale}"

    # SCIEZKA BLEDU: os.replace rzuca -> cel bez zmian, temp posprzatany
    utworzone.clear()
    plik.write_text(oryginal)
    prawdziwy_replace = os.replace

    def padajacy_replace(a, b):
        raise OSError("symulowana awaria zapisu")

    monkeypatch.setattr(ip.os, "replace", padajacy_replace)
    try:
        ip.main([str(tmp_path), "--apply"])
    except OSError:
        pass
    monkeypatch.setattr(ip.os, "replace", prawdziwy_replace)

    assert plik.read_text() == oryginal, \
        "cudzy plik zmieniony mimo bledu zapisu"
    assert utworzone, "sciezka bledu nie utworzyla pliku tymczasowego"
    zostale = [s for s in utworzone if os.path.exists(s)]
    assert not zostale, f"po bledzie zostal plik tymczasowy: {zostale}"

def test_podlozony_tmp_nie_pozwala_nadpisac_cudzego_pliku(tmp_path):
    """ATAK SYMLINKIEM — podatnosc wprowadzona przy naprawie poprzedniego
    blockera: obrona przed obcieciem pliku otworzyla gorsza dziure.

    Zapis szedl przez plik o PRZEWIDYWALNEJ nazwie `<plik>.agentmachi-tmp`.
    Atakujacy podklada tam symlink na dowolny plik, a instalator pisze przez
    niego i konczy kodem 0. Repro z review E5.1: victim.txt zostal nadpisany
    trescia AGENTS.md.

    Nazwa tymczasowego jest teraz losowa (mkstemp, O_EXCL), wiec podlozony
    plik nie jest sledzony."""
    (tmp_path / "AGENTS.md").write_text("# projekt\n")
    ofiara = tmp_path / "victim.txt"
    ofiara.write_text("TRESC OFIARY\n")
    (tmp_path / "AGENTS.md.agentmachi-tmp").symlink_to(ofiara)

    ip.main([str(tmp_path), "--apply"])
    assert ofiara.read_text() == "TRESC OFIARY\n", \
        "instalator pisal przez podlozony symlink"


def test_cel_bedacy_symlinkiem_jest_odrzucany(tmp_path, capsys):
    """`os.replace` na symlinku zastapilby SAM LINK, a zapis przez niego
    dotknalby pliku, ktorego wlasciciel repo nie wskazal. W cudzym repo nie
    zgadujemy intencji — fail-closed."""
    ofiara = tmp_path / "victim.txt"
    ofiara.write_text("OFIARA\n")
    (tmp_path / "AGENTS.md").symlink_to(ofiara)

    assert ip.main([str(tmp_path), "--apply"]) == 1
    assert ofiara.read_text() == "OFIARA\n"
    # Jezyk, nie kontrakt: "dowiązaniem symbolicznym" -> "symbolic link".
    assert "symbolic link" in capsys.readouterr().err


def test_blad_w_drugim_pliku_nie_zapisuje_pierwszego(tmp_path, capsys):
    """ZERO-WRITE. Urwany marker w CLAUDE.md zatrzymywal prace DOPIERO po
    zapisaniu AGENTS.md — instalator zwracal 1, a repo bylo juz w stanie
    posrednim. W cudzym repozytorium czesciowy zapis jest gorszy niz brak
    zapisu, bo nikt nie wie, ktore pliki poszly (repro z review E5.1)."""
    agents = tmp_path / "AGENTS.md"
    agents.write_text("# ok\n")
    (tmp_path / "CLAUDE.md").write_text("# c\n" + ip.POCZATEK + "\nurwane\n")

    assert ip.main([str(tmp_path), "--apply"]) == 1
    assert agents.read_text() == "# ok\n", \
        "AGENTS.md zapisany mimo bledu w CLAUDE.md — czesciowy zapis"
    # Jezyk, nie kontrakt: "nic nie zapisano" -> "nothing was written".
    assert "nothing was written" in capsys.readouterr().err


def test_remove_tez_waliduje_markery(tmp_path):
    """--remove nie moze "czesciowo" usunac podwojnego bloku: zostawilby
    sierote w cudzym pliku, a kod wyjscia 0 sugerowalby sukces."""
    plik = tmp_path / "AGENTS.md"
    podwojny = (ip.POCZATEK + "\na\n" + ip.KONIEC + "\n"
                + ip.POCZATEK + "\nb\n" + ip.KONIEC + "\n")
    plik.write_text(podwojny)
    assert ip.main([str(tmp_path), "--remove", "--apply"]) == 1
    assert plik.read_text() == podwojny


def test_zapis_nie_zmienia_uprawnien_cudzego_pliku(tmp_path):
    """Trzeci z rzedu skutek uboczny naprawy, wszystkie w tym samym miejscu:
    write_text obcinal plik -> tmp o przewidywalnej nazwie dal atak
    symlinkiem -> mkstemp naprawil atak, ale tworzy plik 0600, a os.replace
    przenosi ten tryb na cel. Cudzy AGENTS.md z 0644 stawal sie po cichu
    0600 i przestawal byc czytelny dla innych uzytkownikow (repro E5.2).

    Instalator wchodzi do NIE swojego repo — nie wolno mu zmieniac praw
    plikow, ktorych nie jest wlascicielem."""
    import os
    import stat as _stat

    plik = tmp_path / "AGENTS.md"
    plik.write_text("# projekt\n")
    os.chmod(plik, 0o644)

    ip.main([str(tmp_path), "--apply"])
    assert _stat.S_IMODE(plik.stat().st_mode) == 0o644, \
        "instalator zmienil prawa istniejacego pliku"

    # restrykcyjne prawa tez zostaja nietkniete — w obie strony
    os.chmod(plik, 0o600)
    ip.main([str(tmp_path), "--remove", "--apply"])
    assert _stat.S_IMODE(plik.stat().st_mode) == 0o600


def test_nowy_plik_dostaje_prawa_jak_zwykly_zapis(tmp_path):
    """Plik tworzony od zera ma dostac to, co dalby zwykly zapis (0666 minus
    umask), a nie 0600 z mkstempa."""
    import os
    import stat as _stat

    biezacy = os.umask(0o022)
    os.umask(biezacy)
    ip.main([str(tmp_path), "--apply"])
    oczekiwany = 0o666 & ~biezacy
    assert _stat.S_IMODE((tmp_path / "AGENTS.md").stat().st_mode) == oczekiwany


# --- CLAUDE.md importuje, nie kopiuje ---------------------------------------
#
# Claude Code czyta CLAUDE.md, nie AGENTS.md — dokumentacja mowi to wprost,
# a loader 2.1.261 wylicza CLAUDE.md, .claude/CLAUDE.md, .claude/rules
# i CLAUDE.local.md. Do 2026-09-05 instalator wpisywal pelny kontrakt do OBU
# plikow: dwie kopie, a ustalenie dopisane do jednej ginelo dla drugiego
# harnessu. Teraz kontrakt siedzi w AGENTS.md, a CLAUDE.md dostaje
# `@AGENTS.md`. Ze import miedzy dwiema liniami komentarza HTML naprawde sie
# laduje, zmierzone tego dnia na `claude -p --tools ""`: sentinel z AGENTS.md
# wrocil; w kontroli bez importu — NONE.


def test_CLAUDE_md_dostaje_import_a_nie_kopie_kontraktu(tmp_path):
    ip.main([str(tmp_path), "--apply"])
    agents = (tmp_path / "AGENTS.md").read_text()
    claude = (tmp_path / "CLAUDE.md").read_text()
    assert "take precedence" in agents.lower(), "kontrakt nie trafil do AGENTS.md"
    assert ip.POCZATEK in claude and ip.KONIEC in claude
    assert re.search(r"(?m)^@AGENTS\.md$", claude), \
        "CLAUDE.md nie importuje AGENTS.md"
    assert "take precedence" not in claude.lower(), \
        "kontrakt skopiowany do CLAUDE.md — dwa zrodla prawdy"


def test_stary_uklad_z_kopia_kontraktu_w_CLAUDE_md_zwija_sie_do_importu(tmp_path):
    """Repo zintegrowane starym instalatorem ma pelny blok w CLAUDE.md.
    Nastepny --apply podmienia go w miejscu na import — bez ruszania tresci
    wokol i bez drugiego kompletu markerow."""
    (tmp_path / "AGENTS.md").write_text("# A\n")
    claude = tmp_path / "CLAUDE.md"
    claude.write_text("# C\n\n" + ip.POCZATEK + "\n" + ip.KONTRAKT + ip.KONIEC
                      + "\n\n# Po\n")
    ip.main([str(tmp_path), "--apply"])
    tresc = claude.read_text()
    assert "take precedence" not in tresc.lower(), "stara kopia kontraktu zostala"
    assert "@AGENTS.md" in tresc and tresc.count(ip.POCZATEK) == 1
    assert "# C" in tresc and "# Po" in tresc, "migracja zjadla tekst wokol"


def test_wlasny_import_wlasciciela_wystarcza_i_zdejmuje_nasz_blok(tmp_path):
    """Wlasciciel, ktory poszedl za dokumentacja Claude Code, ma juz
    `@AGENTS.md` w CLAUDE.md. Drugi import bylby smieciem, wiec pliku nie
    ruszamy; a stary blok z kopia kontraktu — zdejmujemy, import zostaje."""
    (tmp_path / "AGENTS.md").write_text("# A\n")
    claude = tmp_path / "CLAUDE.md"
    claude.write_text("@AGENTS.md\n\n# Moje\n")
    ip.main([str(tmp_path), "--apply"])
    assert claude.read_text() == "@AGENTS.md\n\n# Moje\n", \
        "instalator ruszyl CLAUDE.md, ktory juz importuje AGENTS.md"
    assert ip.POCZATEK in (tmp_path / "AGENTS.md").read_text()

    claude.write_text("@./AGENTS.md\n" + ip.POCZATEK + "\nstare\n" + ip.KONIEC + "\n")
    ip.main([str(tmp_path), "--apply"])
    assert claude.read_text().strip() == "@./AGENTS.md"


def test_CLAUDE_md_jako_link_na_AGENTS_md_jest_pomijany_nie_odrzucany(tmp_path, capsys):
    """`ln -s AGENTS.md CLAUDE.md` to drugi uklad z dokumentacji Claude Code
    i zarazem stan docelowy: jeden plik. Fail-closed na symlinku zostaje dla
    kazdego INNEGO celu (`test_cel_bedacy_symlinkiem_jest_odrzucany`) — tu za
    linkiem nie stoi cudzy plik, tylko nasz wlasny cel. Podglad ma to
    powiedziec, a nie przemilczec."""
    agents = tmp_path / "AGENTS.md"
    agents.write_text("# A\n")
    (tmp_path / "CLAUDE.md").symlink_to("AGENTS.md")

    assert ip.main([str(tmp_path)]) == 0
    assert "[skip] CLAUDE.md" in capsys.readouterr().out, "podglad przemilczal link"
    assert ip.main([str(tmp_path), "--apply"]) == 0
    assert (tmp_path / "CLAUDE.md").is_symlink(), "link zastapiony plikiem"
    assert agents.read_text().count(ip.POCZATEK) == 1

    assert ip.main([str(tmp_path), "--remove", "--apply"]) == 0
    assert agents.read_text().strip() == "# A"
    assert (tmp_path / "CLAUDE.md").is_symlink()


# --- kopia dla drugiego harnessu -------------------------------------------
#
# Instalator istnieje DWA razy: raz dla Claude Code, raz dla Codeksa. Skille
# instaluja sie jako samodzielne katalogi (`agentmachi install-skills`), wiec
# to musza byc dwa pliki, a nie symlink — symlink nie przezywa Windowsa,
# na ktorym mierzylismy agentow.

SKRYPTY = [
    Path(__file__).resolve().parent.parent / "agentmachi" / "skills" / harness
    / "agentmachi-join" / "scripts" / "integrate_project.py"
    for harness in ("claude", "codex")
]


def test_obie_kopie_instalatora_sa_IDENTYCZNE():
    """Wszystko powyzej testuje kopie `claude` — patrz `sys.path.insert` na
    gorze pliku. Kopia `codex` dostaje to pokrycie WYLACZNIE przez
    identycznosc, wiec identycznosc jest tu kontraktem, a nie stylem.

    Dlatego asercja jest bajtowa, choc `test_skills.py` odradza takie dla
    tresci skilli — tamto dotyczy prozy `.md`, ktora ma przezyc redakcje.
    Tu redakcji nie ma: to ten sam program dwa razy.

    Dowod, ze plot jest potrzebny, a nie ostrozny. `e29819a` ("instalator
    kontraktu przestaje zostawiac pusty plik po --remove") wszedl tylko do
    kopii `claude`. Zmierzone 2026-08-23 na czystym repo, wariantem `codex`:
    `--apply` a potem `--remove --apply` zostawialo AGENTS.md i CLAUDE.md
    po 0 BAJTOW, widoczne jako `?? AGENTS.md` w `git status` CUDZEGO repo —
    dokladnie ta awaria, ktora tamten commit opisuje jako naprawiona.
    Suita byla wtedy zielona (708 passed, exit 0) i nie mogla tego zlapac:
    import na gorze tego pliku siega tylko do `claude`.

    Gdy rozjazd stanie sie kiedys CELOWY, ten test sie KASUJE razem
    z uzasadnieniem — nie obchodzi sie go kopiowaniem asercji do drugiej
    kopii, bo wtedy plot znowu bedzie pilnowal jednej strony."""
    claude, codex = (sciezka.read_bytes() for sciezka in SKRYPTY)
    assert claude == codex, (
        "kopie instalatora sie rozjechaly — cala reszta tego pliku testuje "
        f"wylacznie {SKRYPTY[0]}, wiec {SKRYPTY[1]} jest teraz NIETESTOWANA:\n"
        + "".join(difflib.unified_diff(
            claude.decode().splitlines(keepends=True),
            codex.decode().splitlines(keepends=True),
            fromfile="claude", tofile="codex"))
    )


@pytest.mark.parametrize("tresc", [
    b"# Projekt\r\nzasada\r\n", b"# Projekt\nzasada\n", b"a\r\nb\nc\r\n",
    "za\u017c\u00f3\u0142\u0107\r\n".encode()])
def test_cudze_konce_linii_przezywaja_wpiecie_i_wypiecie(tmp_path, tresc):
    plik = tmp_path / "AGENTS.md"
    plik.write_bytes(tresc)
    assert ip.main([str(tmp_path), "--apply"]) == 0
    po = plik.read_bytes()
    assert po.startswith(tresc)
    if b"\n" not in tresc.replace(b"\r\n", b""):
        assert b"\n" not in po.replace(b"\r\n", b""), "blok ma inne konce linii"
    assert ip.main([str(tmp_path), "--apply"]) == 0
    assert plik.read_bytes() == po
    assert ip.main([str(tmp_path), "--remove", "--apply"]) == 0
    assert plik.read_bytes() == tresc


def test_plik_nie_w_utf8_zostaje_nietkniety(tmp_path, capsys):
    plik = tmp_path / "AGENTS.md"
    plik.write_bytes(b"\xff\xfe zle")
    assert ip.main([str(tmp_path), "--apply"]) == 1
    assert plik.read_bytes() == b"\xff\xfe zle"
