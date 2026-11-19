# BannedFromHeaven arcade

Four original, self-hosted arcade games with original canvas artwork:

- **Hammer-Time — Hazard Edition:** 90-second scrolling platform rounds with double-jumps, dash invulnerability, three different telegraphed short-range hazard sprays, mallet deflections, armoured opponents, multi-level ledges, breakable crates, combo multipliers up to ×4, and shield/health/rapid-mallet pickups. The clothed opponents emit DNA/biohazard icons from the pelvis; all projectiles expire after 23 frames and fade over their last eight. Opponent defeats give 10/15/20 base points, reflected defeats add five, crates and pickups add five. Three lives. Controls: arrows/A-D, ↑/W double jump, Space swing, Shift dash; touch equivalents provided.
- **Fappy Turd:** fap through the gates; one point per gate.
- **Spunk Invaders:** swimming tadpole projectiles turn egg invaders into fading
  embryos rendered from `/static/Embryo.png`. Ten points per egg, plus 25 per wave.
- **Hell Serpent:** steer around a 24×28 garden and collect souls; ten points each.
  Its smooth, skin-tone body uses the same `Spaceship.png` asset for its rotating head.

`core.js` holds deterministic integer-only rules. `art.js` contains the original
canvas artwork; `play.js` supplies keyboard/touch controls, pausing, input recording
and score saving. The matching server rules live in `app/arcade/rules.py`.
These arcade files and the matching replay rules are covered by the MIT license
in this directory. The license does not relicense unrelated website code.
The user-supplied `app/static/Embryo.png` and `app/static/Spaceship.png` assets are
separate from the original MIT-licensed canvas artwork; the arcade code licence
does not grant rights to those images.
Artwork and UI cache updates use `ASSET_VERSION` in `app/games.py`, independently
of the gameplay rules version and existing leaderboards.

## Scores

Rounds run at 30 simulation ticks per second and finish after at most five minutes
of active simulation. The server issues a fresh seed and a round ID tied to the
signed-in account. At game over it replays the recorded controls, validates elapsed
wall time, and computes the score itself. It rejects incomplete rounds, duplicate
or invalid events, forged scores, reused round IDs and submissions from another
account. An identical retry is idempotent so a dropped response does not lose a score.
Rounds expire 30 minutes after creation. Starting another round of the same game
abandons the previous unfinished round.

Each user has one best positive score per game and rules version. Ties favour the
best set first. Replay validation prevents simply posting arbitrary numbers; it
cannot distinguish a human from a program producing valid controls. If the rules
change, increment the relevant game version in both implementations so incomparable scores
are kept on separate leaderboards. `game_rules_version()` / `rulesVersion()` select
Hammer-Time version 2 while the other games retain version 1. Earlier Hammer-Time
scores remain stored under version 1; Hazard Edition uses its own board.

## Validation

Run `node tests/check_arcade_js.cjs` from the repository root to replay the recorded
round fixtures in JavaScript. The same fixtures are checked on the server by
`jokeDB=/tmp/arcade-test.db python -m unittest discover -s tests -p test_arcade.py`.
`tests/fixtures/hammer_snapshots.json` also records complete matching JavaScript
states across four seeds; the Python suite verifies every hazard, pickup and counter.
Always use an explicitly disposable `/tmp/` database for tests.

Hammer-Time artwork is in `hammer-characters.png`, a transparent 2×2 atlas generated with the built-in image tool from user-provided references. The source rectangles and mallet drawing are in `hammer_art.js`; deterministic rules are mirrored in `hammer.js` and `app/arcade/hammer.py`.
