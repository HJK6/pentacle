# Pentacle style guide

Read this before you design or build a Pentacle screen, on web or on the phone. It states the rules and names the file that owns each value. The values live in those files only: read them there, and never retype a colour, a size or an icon path into a document, a mock-up or a second source file.

The phone app is a separate repository. Its own rules and its full colour table are in [Mobile themes](https://github.com/HJK6/pentacle-mobile/blob/main/docs/THEMES.md).

## Where each value lives

| What | Web (this repository) | Phone (`pentacle-mobile`) |
|---|---|---|
| Colours | The token block at the start of `renderer/next/style.css` | `constants/themes/{cosmic,dark,light}.ts` |
| Type, spacing | The same block (`--font`, `--display`, `--label`, `--mono`, `--radius`); faces in `renderer/next/fonts/` | `constants/themes/shared.ts` (`Fonts`, `TypeScale`, `Spacing`); faces in `assets/fonts/` |
| Navigation and control icons | `icons` in `renderer/next/entry.js`; a control's own icon sits in the view that owns it | Tab icons in `app/(tabs)/_layout.tsx`; a control's own icon sits in its component |
| Lane icons | Rows of `pentacle-chat-core/lane_icons.json`, drawn by `renderer/next/lane_glyph.js` | Rows of the same table, drawn by `src/components/lanes/LaneIcon.tsx` |
| Lane symbols: keys, drawings, groups and keywords | `pentacle-chat-core/lane_icons.json` | The same table through `pentacle-chat-core` |
| Lane colours | `pentacle-chat-core/lane_hues.json`; the daemon stores one swatch on each lane | No copy yet; add the same table when the phone first draws a lane's colour |
| Host sigils, including the assistant's lamp | `renderer/src/cosmic_components.ts`; the lanes map draws the lamp from `LAMP_PATH` in `renderer/next/lanes_map.js` | `src/components/MachineSigil.tsx` |
| Logo | `renderer/next/pentacle.png`; see [branding](branding.md) | `assets/images/`; see that repository's `docs/branding.md` |

[The cosmic theme guide](desktop_cosmic_theme.md) covers only the scoped layer of the classic chat surface. The current web client takes its Cosmic values from the token block above.

## Themes

Web ships Dark, Light and Cosmic, and starts in Dark. The phone ships Cosmic, Dark and Light, and starts in Cosmic. Every screen must work in all three.

- Use a named token for every colour. A screen never carries a colour literal. The phone enforces this with a test; on web, add a token to all three theme blocks when no existing one fits.
- Text set on an accent or attention fill uses the token made for it (`--ink` on web, `onAccent` on the phone).
- Design in the default theme of each surface first, then check the other two.

## What colour means

- **Accent (green)** marks what is live, selected or the main action.
- **Amber** marks what waits on the operator: an unanswered question, a count that needs attention.
- **Red** marks stop, failure and critical severity.
- **A lane's colour** belongs to the lane and to what is filed in it. The daemon gives each lane one of the swatches in `lane_hues.json`. Nothing else takes a colour from that table.
- **A host's accent** comes from its sigil skin and is used only on that host's sigil, ring and tags.

No state is told apart by colour alone. Working, idle, queued, sending, sent, failed and blocked each keep their own shape or word, and blocked is always drawn with a striped pattern.

## Type

- Web body text is the system sans at 15 px. Titles use `--display`, small labels use `--label`, and metadata, counts and code use `--mono`. Cosmic swaps the display face to Rajdhani and sets labels in uppercase mono through those same tokens, so a rule that uses the tokens follows the theme without a theme check.
- The phone uses Rajdhani for interface text and JetBrains Mono for metadata, code and tab labels, at the sizes in `TypeScale`. Cinzel is for rare ornamental accents.
- Pick a size already in use on that surface. Add a new one only when none fits.

## Shape

- Web cards use `--radius`. Buttons and rows inside a card use the smaller radii already in `style.css` (9 to 12 px); round marks are full circles.
- Phone cards and bubbles use the bevel sizes in `Spacing`, drawn by `Bevel`.
- Surfaces are flat. Do not add a shadow or glow that the owning token set does not already define.

## Icons

- Reuse an icon that exists. Look in the files above before drawing anything.
- Draw a new icon on a 24-unit grid as an outline: no fill, `currentColor` stroke, round caps and joins. Use the stroke weight of the set it joins: 1.5 for web navigation and controls, 1.7 for lane icons, 2 for phone tabs.
- Sigils are a separate family on a 64-unit grid with a 2.4 stroke. Copy a sigil from its source; never redraw one.
- A lane symbol exists in one place, a row of `pentacle-chat-core/lane_icons.json`: key, label, group, keywords and a glyph made only of `path`, `circle` and `rect`. The daemon, the web and the phone all read that file, so a new row needs no code. A key has at most nine letters. Paths use only the commands M L H V C S A Z, and every end point stays inside 0 to 24. Change the file with the same bytes in both repositories ([shared files](web_work_lanes.md#the-lanes-card-in-the-new-web)).
- A lane or project is never drawn with letters. A missing or unknown key draws the table's `fallback` glyph, marked `data-icon="unknown"` on the web and `lane-icon-unknown` on the phone.
- An icon takes its colour from the text colour of its control. Do not hard-code one.

## Motion

- Motion shows where a thing came from and where it goes back to. The lanes card and the lanes map are the reference. Decorative motion is not added.
- Reuse the timings in place: the lanes card pushes in 430 ms and pops in 340 ms (`renderer/next/lanes_motion.js`), and the lanes map moves in 460 ms on both web and phone.
- Every animation has a reduced-motion path that jumps to the end state.

## Words on screen

- Hide a control that cannot be used; do not show it disabled with an explanation.
- A screen carries no explanatory label, hint or caption beyond the approved design.
- Phone tab labels are short, uppercase, and stay under their icons.

## Mock-ups

- Use the [Design library’s theme styles](design-library.md#theme-styles-for-mock-ups) for tagged text. The generated mobile data follows the app source. Regenerate it instead of editing it.
- Build a mock-up from the production values: load the token block, the fonts and the icon tables from the files above, or copy them whole from the current revision. Hand-drawn stand-ins for an existing icon or colour are a defect.
- State which theme each screen shows. Show the default theme of the surface unless the design is about another one.
- Publish through the [Design library](design-library.md). A design that needs a new token, icon or timing says so, and the change that builds it adds the value to the owning file.
