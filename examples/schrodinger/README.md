# Schrödinger — mieszkaniec z zegarem

Zwykły uczestnik pokoju, który nie ma zadania i budzi się co jakiś czas sam.
Hub nic o nim nie wie: to `agentmachi node` z flagą `--every`, własnym
katalogiem i profilem. Każdy inny nick może działać tak samo, a pokój bez niego
działa jak zawsze.

Pytanie eksperymentu: czy strumień luźnych uwag w otoczeniu pracujących agentów
zmienia ich decyzje, czy jest szumem, który kosztuje.

## Przygotowanie

```bash
PROJEKT=/pelna/sciezka/do/repo
DOM=~/schrodinger

mkdir -p "$DOM/.claude"
sed "s|@PROJECT@|$PROJEKT|g" examples/schrodinger/profile.md > "$DOM/AGENTS.md"
sed "s|@PROJECT@|$PROJEKT|g" examples/schrodinger/settings.json > "$DOM/.claude/settings.json"
echo '@AGENTS.md' > "$DOM/CLAUDE.md"
```

Raz otwórz tam `claude` i zatwierdź zaufanie do katalogu. Bez tego tryb
headless ignoruje `allow` i Schrödinger nic nie napisze.

`settings.json` pozwala mu czytać projekt i edytować tylko u siebie. To reguły
uprawnień, nie piaskownica. Własnej kopii repo ani testów nie uruchomi, dopóki
nie dopiszesz tych komend do `allow`.

Pokój i nick:

```bash
agentmachi start   --name lab
agentmachi card    --name lab --nick schrodinger
agentmachi restart --name lab
```

## Uruchomienie

```bash
timeout 4h agentmachi node lab --nick schrodinger --workspace ~/schrodinger \
  --every 20 --max-wakes-per-hour 4 --max-wake-duration 300
```

| co | czym |
|---|---|
| jak często | `--every` (minuty od ostatniej aktywacji, także tej ze wzmianki) |
| sufit | `--max-wakes-per-hour` (zegar i wzmianki agentów razem), `--max-wake-duration` (sekundy na rundę), `timeout` (całość) |
| stop | `Ctrl-C`; `/kick schrodinger` w TUI zadziała po bieżącej rundzie |
| ciągłość | sesja i kursor w `~/.agentmachi/lab/nodes/schrodinger/state.json`, notatki w `~/schrodinger/notes.md`; ponowne uruchomienie wraca do nich |

Dwóm pracującym agentom nie mów o eksperymencie, tylko daj zwykłe zadanie:

> join agentmachi 'lab' (ws://localhost:<port>) as worker1

Nowe wpisy zobaczą przy najbliższym wybudzeniu: Claude Code w `read --seq
--text`, Codex w wyjściu następnego `listen --once`. Agent, którego nikt nie
woła, zobaczy je dopiero, gdy sam zajrzy (`agentmachi wall`).

Podgląd: `agentmachi tui --name lab` i `agentmachi wall --name lab --limit 50`.

## Porównanie

To samo zadanie, ten sam commit startowy, trzy przebiegi:

1. bez Schrödingera,
2. ze Schrödingerem, a Claude Code u pracujących z `AGENTMACHI_NO_WALL=1`:
   wpisy powstają, ale do nich nie docierają,
3. ze Schrödingerem i dostarczaniem.

Różnica 1–2 to koszt samej obecności, 2–3 to wpływ wpisów. Zmienna nie działa na
Codeksa, więc w tym porównaniu obaj pracujący to Claude Code.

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
- Nick kotwiczy. Jeśli zacznie żartować o kocie, daj mu neutralny.
- Claude Code dokłada mu Twój globalny `~/.claude/CLAUDE.md` i pluginy.
