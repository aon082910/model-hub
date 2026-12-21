# Model Hub design rules

Read this before you change `app/static/style.css`, `app/static/index.html` or the markup that `app/static/app.js` builds. It is short on purpose. If a change needs something this file does not cover, add the rule here first, then build it.

## Reference

**Printables** (printables.com: the 3D Models list, a model page and the settings pages). Printables is the model site the library imports from most, and the look 3D-printing people know. Values below come from Printables' live 3D Models page (its styles and a 1920px screenshot), read on 2026-12-20. Model Hub should feel like that:

- A white page. Cards and side lists are white boxes with a 1px light gray line and square corners. No shadows.
- A two-part top: a thin light gray strip (search, account) and under it a white bar with the name and the sections as plain dark words. The current section has a bar under it.
- One brand color: Printables orange, for the current section bar, the current sort, the main button and links. Everything else is black, white and gray.
- Model cards: a picture on top that fills the card, then the name in dark semi-bold text, then small gray numbers.
- Buttons are nearly square (2px corners). The plain button is white with a gray line; it turns dark on hover.
- Lists on the side are boxes split by 1px lines.

What we change on purpose:

- No Atlas Grotesk webfont. The app loads nothing from outside the container, so it asks for `Atlas Grotesk Web` first and falls back to system fonts.
- Printables' orange `#fa6831` with white text is 3.0:1, under WCAG AA. In the light theme the orange is `#c2410c` (5.2:1 with white, 5.2:1 as text). In the dark theme it is `#fa6831` with dark text (5.8:1).
- Printables' gray text `#808080` is 3.9:1 on white; we use `#6b6b6b` (5.3:1).
- Printables' blue links (`#3399ff`, 3.0:1) are not used: links are the accent color.
- Model Hub keeps its dark theme, its "follow my device" choice and its accent choices. The default for a browser that has never picked is now **light**, like Printables. A browser that already picked a theme keeps it.
- No Printables logo or wording. Model Hub keeps its own name.

## Colors

| Token | Light | Dark | Use |
|---|---|---|---|
| `--bg` | `#ffffff` | `#1c1c1c` | Page background. |
| `--strip` | `#f5f5f5` | `#161616` | The thin top strip, table headers, hovered rows. |
| `--panel` | `#ffffff` | `#262626` | Cards, panels, inputs. |
| `--border` | `#e0e0e0` | `#3a3a3a` | Card lines and row rules. |
| `--control` | `#8c8c8c` | `#767676` | Borders of inputs, selects and plain buttons. 3:1 or more. |
| `--text` | `#2a2a2a` | `#e8e8e8` | Body text and names. |
| `--muted` | `#6b6b6b` | `#a3a3a3` | Meta, labels, numbers. 5:1 or more. |
| `--accent` | `#c2410c` | `#fa6831` | Current section bar, main button, links, selection. |
| `--accent-ink` | `#ffffff` | `#1c1c1c` | Text on `--accent`. |
| `--thumb-bg` | `#f0f0f0` | `#161616` | Behind model pictures. |
| `--ok` | `#1a7f45` | `#4cc17f` | Printed, done, in stock. |
| `--warn` | `#a15c00` | `#f0b44c` | Low stock, building, stars. |
| `--danger` | `#c62828` | `#ff6b6b` | Failed, over budget, delete. |
| `--info` | `#1f6fd1` | `#6aa5ff` | Planned prints, groups. |

Update badge: `#2a2a2a` on Printables yellow `#ffd714` (10:1).

Other accents (Settings, Appearance): blue `#1f6fd1` / `#4f8ef7`, green `#1a7f45` / `#3fbf7a`, purple `#7c4ddb` / `#a78bfa`, pink `#c2337a` / `#f472b6` (light / dark). "Orange" is the default. Each passes AA with `--accent-ink`.

## Fonts

- One family: `"Atlas Grotesk Web", -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif`. Body 15px, line height 1.45.
- App name: 20px, weight 700.
- Page titles (`h2`, `.page-title`): 28px, weight 600. Section titles (`h3`) 16px weight 600.
- Section names in the top bar: 15px, weight 500, `--text`.
- Card names: 15px weight 500. Meta and numbers: 12 to 13px `--muted`.

## Spacing and shape

- Base unit 4px. Page side padding 24px (12px on phones). Cards 12 to 16px apart.
- Corners: 2px for buttons, inputs and chips' outer box; 0 for cards, panels and pictures. Full pills only for status badges.
- No shadows. The only depth is the 1px `--border` line.

## Panels

- `.panel`, `.card`, `.stat-card`, `.chart`, `.project-card`, `.match-row`, `.result-card` and the other boxes: `--panel`, 1px `--border`, square corners, no shadow.
- Hover on a clickable card: the line turns `--text`.
- Model card: the picture fills the top edge to edge on `--thumb-bg`; name and meta sit below in 10px 12px padding.
- Titles inside a panel are plain semi-bold text, no colored bar.

## Tables

- Header cells: `--muted`, 12.5px, weight 600, normal case, on `--strip`.
- Rows: 8px padding, 1px `--border` rule. Hover on clickable rows: `--strip`.
- Fact tables (`.facts`): label column `--muted`, no header row.

## Forms and buttons

- Inputs, selects, text areas: `--panel`, 1px `--control`, 2px corners, 7px 10px padding. Focus: 2px `--accent` outline.
- Plain button: `--panel`, `--text`, 1px `--control`, 2px corners, weight 500. Hover: line `--text`.
- Main button (`button.primary`): `--accent` fill, `--accent-ink` text, no line.
- Danger button: `--danger` text and line.
- Current state on a button (view switches, viewer tools): `--accent` fill, `--accent-ink` text.
- Top bar sections are words, not buttons: no fill; the current one has a 3px `--accent` bar under it.

## Tags

- `.chip`: 12px, 1px `--border`, 2px corners, `--muted` text, `--panel` fill. Like Printables' tag list.
- Status badges (`.status-badge`): full pill, 1px line and text in the status color (`--ok`, `--warn`, `--danger`).

## Words in the UI

- Sentence case for titles and buttons: "Rescan library", "Print queue", "Tag all (AI)". Product names keep their case.
- Plain words. Numbers with units ("14.03 cm³", "1.2 kg").

## Do not

- Do not load webfonts, icons or scripts from outside the container.
- Do not add shadows, gradients or rounded cards.
- Do not put white text on the bright orange `#fa6831`.
- Do not hard-code colors in rules; use the tokens so both themes and all accents work.
