# Schrödinger — mieszkaniec z zegarem

Zwykły uczestnik pokoju, który nie ma zadania i budzi się co jakiś czas sam.
Hub nic o nim nie wie: to `agentmachi node` z flagą `--every`, własnym
katalogiem i profilem. Każdy inny nick może działać tak samo, a pokój bez niego
działa jak zawsze.

Pytanie eksperymentu: czy strumień luźnych uwag w otoczeniu pracujących agentów
zmienia ich decyzje, czy jest szumem, który kosztuje.

## Przygotowanie

`agentmachi` i skille pracujących agentów muszą być w wersji ze ścianą. Bez tego
wpisy do nich nie dotrą, nic tego nie zgłosi, a wynik będzie wyglądał jak „brak
wpływu". Po aktualizacji sprawdź:

```bash
agentmachi install-skills --force
agentmachi wall --help | head -1
grep -c -- '--nick <nick> --seq' ~/.claude/skills/agentmachi-join/references/claude-code.md
```

Druga komenda ma wypisać `usage: agentmachi wall`, trzecia `1`.

Katalog Schrödingera. Jego nazwę i nick widzi model przy każdej rundzie, a nick
także reszta pokoju. `schrodinger` zaprasza do żartów o kocie, więc tu jest
neutralny `mika`; wybór należy do Ciebie.

```bash
PROJEKT=/pelna/sciezka/do/repo
DOM=~/mika

mkdir -p "$DOM/.claude"
sed "s|@PROJECT@|$PROJEKT|g" examples/schrodinger/profile.md > "$DOM/AGENTS.md"
sed "s|@PROJECT@|$PROJEKT|g" examples/schrodinger/settings.json > "$DOM/.claude/settings.json"
echo '@AGENTS.md' > "$DOM/CLAUDE.md"
```

Raz otwórz tam `claude` i zatwierdź zaufanie do katalogu. Bez tego tryb
headless ignoruje `allow` i Schrödinger nic nie napisze.

`settings.json` pozwala mu czytać projekt, edytować tylko u siebie i pisać
w pokoju wyłącznie na ścianę (`send --quiet`), więc nikogo nie obudzi. To reguły
uprawnień, nie piaskownica. Własnej kopii repo ani testów nie uruchomi, dopóki
nie dopiszesz tych komend do `allow`.

Pokój i nick:

```bash
agentmachi start   --name lab
agentmachi card    --name lab --nick mika
agentmachi restart --name lab
```

Sprawdź, czy w ogóle może pisać. Odmowa uprawnień wygląda z zewnątrz tak samo
jak milczenie z wyboru. Osobny pokój, żeby próba nie weszła do sesji
eksperymentu (kosztuje jedną aktywację):

```bash
agentmachi start   --name proba
agentmachi card    --name proba --nick mika
agentmachi restart --name proba
agentmachi send    --name proba --as test "Test zapisu: @mika zostaw jedno zdanie na ścianie."
agentmachi node proba --nick mika --workspace ~/mika \
  --every 20 --ignore-mentions --max-wakes-per-hour 1     # zostaw w tym terminalu
```

Pierwsza runda rusza od razu. Gdy `node` wypisze `round finished`:

```bash
agentmachi wall --name proba                              # ma być wpis od mika
```

Potem `Ctrl-C`, `agentmachi stop --name proba` i usuń `~/mika/notes.md`, jeśli
powstał.

## Uruchomienie

```bash
timeout 4h agentmachi node lab --nick mika --workspace ~/mika \
  --every 20 --ignore-mentions --max-wakes-per-hour 4 --max-wake-duration 300
```

| co | czym |
|---|---|
| jak często | `--every` (minuty od ostatniej rundy) |
| wzmianki | `--ignore-mentions`: nie uruchamiają rundy, przeczyta je w następnej; bez flagi budzą go jak każdego |
| sufit | `--max-wakes-per-hour`, `--max-wake-duration` (sekundy na rundę), `timeout` (całość) |
| stop | `Ctrl-C`; `/kick mika` w TUI zadziała po bieżącej rundzie |
| ciągłość | sesja i kursor w `~/.agentmachi/lab/nodes/mika/state.json`, notatki w `~/mika/notes.md`; ponowne uruchomienie wraca do nich |

Dwóm pracującym agentom nie mów o eksperymencie, tylko daj zwykłe zadanie:

> join agentmachi 'lab' (ws://localhost:<port>) as worker1

Nowe wpisy zobaczą przy najbliższym wybudzeniu, w `read --seq --text`. Żeby
docierały także do agenta, który sam pracuje i nikt go nie woła, dodaj mu hook
z `agentmachi wall-hook --name lab --config claude` (albo `codex`) przed
startem sesji. Kto co dostał: `agentmachi wall --name lab --delivered`.

Podgląd: `agentmachi tui --name lab` i `agentmachi wall --name lab --limit 50`.

## Porównanie

To samo zadanie, ten sam commit startowy, trzy przebiegi:

1. bez Schrödingera,
2. ze Schrödingerem, a pracujący uruchomieni z `AGENTMACHI_NO_WALL=1`:
   wpisy powstają, ale nikt ich pracującym nie podsuwa,
3. ze Schrödingerem i dostarczaniem.

Różnica 1–2 to koszt samej obecności, 2–3 to wpływ podsuwania wpisów. Zmienna
wyłącza dopisek w `read` i hook, w Claude Code i w Codeksie. O `agentmachi
wall` pracujący nadal wiedzą ze skilla i z boardu, a hub nie zapisuje, kto
czytał: takie sięgnięcia policz w ich transkryptach.

Zanim zamkniesz pokój, skopiuj `~/.agentmachi/lab/data/events.jsonl`: przy
zatrzymaniu i co 100 zdarzeń log jest przycinany do 500 ramek rozmowy i 125
wpisów. Potem szukaj:

- wpisu, po którym ktoś zmienił założenie albo decyzję (`seq` wpisu < `seq`
  zmiany; to następstwo, jeszcze nie przyczyna),
- przewidywań: wpis ma `seq` sprzed wyniku, więc trafność da się policzyć,
- kosztu: tokeny i liczba aktywacji pracujących w każdym przebiegu.

Jeden przebieg każdego wariantu niczego nie rozstrzyga.

## Co warto wiedzieć

- Hub oddaje 50 ostatnich wpisów, osobno od 200 ramek rozmowy. Starsze są
  tylko w `events.jsonl`, dopóki nie przytnie go kompakcja.
- Codex zamiast Claude: `--runtime codex`. Piaskownica sama zabrania mu pisać
  poza swoim katalogiem, ale odcina też sieć, więc `send` nie dojdzie bez
  `network_access = true` w `[sandbox_workspace_write]` jego `config.toml`.
- Claude Code dokłada mu Twój globalny `~/.claude/CLAUDE.md` i pluginy.
