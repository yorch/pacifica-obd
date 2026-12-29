# Screenshots

Every picture here shows **demo mode**: a made-up Pacifica Hybrid with an active misfire
(`P0300`), a past fault in the instrument cluster and one module that does not answer. No
real vehicle data is involved. To click through it yourself, with no car and no adapter:

```sh
uv sync --extra web
uv run pacifica-obd web --demo --open
```

Choose a picture to go to its description and full-size version.

| | | |
|---|---|---|
| [![Dashboard](images/dashboard.webp)](#dashboard) **Dashboard** | [![Live data](images/live.webp)](#live-data) **Live data** | [![Modules and codes](images/modules.webp)](#modules-and-codes) **Modules & codes** |
| [![Repairs](images/repairs.webp)](#repairs) **Repairs** | [![One page for a mechanic](images/mechanic-page.webp)](#one-page-for-a-mechanic) **Mechanic's page** | [![Hybrid battery](images/battery.webp)](#hybrid-battery) **Hybrid battery** |
| [![Assistant](images/assistant.webp)](#assistant) **Assistant** | [![Capture](images/capture.webp)](#capture) **Capture** | [![Database](images/database.webp)](#database) **Database** |
| [![Identifiers](images/dids.webp)](#identifiers) **Identifiers (DIDs)** | [![Raw console](images/raw.webp)](#raw-console) **Raw console** | [![Security access](images/security.webp)](#security-access) **Security 0x27** |
| [![Guarded writes](images/writes.webp)](#guarded-writes) **Writes** | [![Settings](images/settings.webp)](#settings) **Settings** | [![Terminal UI](images/tui-codes.webp)](#terminal-ui) **Terminal UI** |

## Everyday screens

### Dashboard

The pre-trip check: one verdict in plain words, what to do next, why, and what could not
be checked.

![Dashboard after a pre-trip check, with the verdict Do not drive](images/dashboard.webp)

The same screen in the dark theme:

![Dashboard in the dark theme](images/dashboard-dark.webp)

### Live data

Gauges and a chart of the values you choose, as they change.

![Live data with five gauges and a chart of their last seconds](images/live.webp)

### Modules and codes

Every control module that answered, its trouble codes and its identity.

![List of modules, with the engine computer open on an active P0300 code](images/modules.webp)

### Repairs

A scan before and after the work, and what changed between them.

![Result of a repair: one code is still there](images/repairs.webp)

### One page for a mechanic

A summary to print, made from **Reports** or from a repair.

![One-page diagnostic summary with codes, freeze frame and what was not checked](images/mechanic-page.webp)

### Hybrid battery

How even the cells are, with the weakest one marked. The addresses of these values are not
verified on a vehicle, and the screen says so.

![Hybrid battery screen with a bar for each of 32 cells, cell 8 the weakest](images/battery.webp)

### Assistant

Optional. The verdict in red is worked out by the tool, not by the model. The text under it
comes from the built-in offline test provider; a real model writes its own answer. See
[AI assistant setup](ai-setup.md).

![Assistant answering whether the car is all right for a trip](images/assistant.webp)

Conversations can be saved on this computer, if you turn that on, to open, continue or
delete later:

![List of two saved conversations, each with a Delete button](images/assistant-saved.webp)

## On a phone

| Dashboard | Hybrid battery |
|---|---|
| ![Dashboard on a phone](images/dashboard-phone.webp) | ![Hybrid battery on a phone](images/battery-phone.webp) |

## Saved data

### Capture

Reads every module once and saves the result.

![Finished capture of eight modules](images/capture.webp)

### Database

Everything saved on this computer, with filters and CSV export.

![Database screen listing three saved sessions](images/database.webp)

## Expert screens

### Identifiers

Part numbers, software versions or any other identifier of one module.

![VIN and part number read from the engine computer](images/dids.webp)

### Raw console

One command at a time, classified before it is sent.

![Raw console after sending 22F190, with the reply](images/raw.webp)

### Security access

Which key algorithm fits a module. This server is read-only, so it cannot send a key.

![Security access screen naming the algorithm for module 744](images/security.webp)

### Guarded writes

Only there when the server was started with `--allow-writes`. Nothing has been sent in this
picture: the request is previewed and still needs a typed confirmation.

![Preview of a write request with the current value and a Confirm and send button](images/writes.webp)

### Settings

![Settings screen with the safety state and the AI assistant's provider](images/settings.webp)

## Terminal UI

`uv run pacifica-obd tui`, against the fake adapter of the test suite. The pre-trip check
(key `k`) gives the same verdict as the Dashboard, below what it found:

![Terminal UI after a pre-trip check, with the verdict Do not drive](images/tui-check.webp)

After reading the trouble codes of all modules (key `d`):

![Terminal UI with a table of trouble codes per module](images/tui-codes.webp)

The help screen (key `?`) lists every action:

![Terminal UI help with the list of keys](images/tui-help.webp)

## Taking them again

After a change to a screen, run this from the repository root. It needs Node with
`playwright`, and takes under a minute:

```sh
uv sync --extra web
node tools/screenshots/take.js            # all of them
node tools/screenshots/take.js battery    # only those with "battery" in the name
```

It starts throw-away demo servers and writes WebP files to `docs/images/`. Never add a
picture taken with a real car connected: it would show the VIN.
