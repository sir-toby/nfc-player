# Enclosure

3D-printed box for the reader, the four buttons and the encoder, plus the figure base. Modelled in Python with [build123d](https://github.com/gumyr/build123d). Status: **test prints pending**, the full box is not printed yet.

![Outside](images/outside.png)

## Files

| Path | What |
|---|---|
| [`model.py`](model.py) | The parametric model. All dimensions live at the top. Also writes one STL per part to `out/` for the renders |
| [`export_print.py`](export_print.py) | Writes the print files (STL + STEP) to `print/`, already oriented for the bed |
| [`print/`](print/) | The print files, see [below](#print-files) |
| [`render/`](render/) | three.js page + Playwright script that renders the views in [`images/`](images/) |
| [`images/`](images/) | Renders of the current state |

```sh
python -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python export_print.py   # print/
.venv/bin/python model.py          # out/*.stl for the renders
cd render && npm ci && cd ..
node render/shoot.js outside,xray,top,file:gehaeuse   # → out/*.png
```

`shoot.js` needs `playwright-core` (or `PLAYWRIGHT_CORE=<path>`) and a Chromium (`CHROMIUM=<path>`, default `/usr/bin/chromium`). To look at all views in a browser, serve this folder (`python3 -m http.server`) and open `render/index.html?view=<name>`.

## Parts as measured

Measured by hand on the delivered parts, in mm.

**Reader ACR1552U:** taken out of its housing because the USB cable is soldered on directly. It goes in as a **bare PCB**.

- PCB 90 × 58, ~1.6 thick.
  - Components ~3 high on the back.
  - On the front (SIM socket side) only in the electronics part. The antenna area (~55 × 58, the end away from the solder joint) is flat.
- **Small holes, 3 per long side.** Measured from the edge with the solder joint: 13, 16 and 79.5.
  - **Screws:** the holes at ~13 and ~79, centre to centre **66 lengthwise × 53 across**. Measured first as 66.5 × 52.5; test print 1 showed −0.5 / +0.5. In the model at 13.25 and 79.25 from the solder edge, 2.5 from the long edge.
  - **Locating pegs:** the holes at 16 (Ø ~1). The original housing had small plastic pegs there.
- **Big holes:** Ø ~5, centre 6 from the short and 5 from the long edge. Unused.
- **Solder joint** at the short edge: **~10 stiff**, then 6 cm of flexible cable to the Y splitter.
- **Original screws:** self-tapping, Ø ~2, length ~4.5, head Ø ~3. Four are reused.
- **Ferrite sheet from the original housing:** 55 × 55, notched at the screw holes. It sits behind the antenna on the back of the PCB and ends at the level of the big holes. **Keep it:** it shields the antenna from the metal behind it.
- **Orientation as in the original housing:** SIM side up, facing the figures. The back lies on the ferrite.

**Zero Delay encoder:**
- Board **85 × 35**, ~20 high with the plugs.
- Holes ~3 from the corners, irregular.
- Cables: USB ~15 cm, to the buttons ~17 cm.

**Y splitter:** the hub is just a Y cable.
- Body **35 × 13 × 7**. The Pi end is tapered.
- Cable before the split: 4–5 thick.
- One branch is soldered to the reader, one goes to the encoder.

**Buttons, 30 mm arcade** (dealer drawing, roughly checked on the parts):

| Dimension | mm |
|---|---|
| Bezel, outer | Ø 32.8 |
| Plunger | Ø 24.7 |
| Body below the bezel | Ø 28.3 |
| Across the snap latches | Ø 29.7 |
| Across the side tabs | Ø 37.5 |
| Below the bezel, incl. panel | 22.0 |
| Above the panel | 7.9 |

**Tags:** NTAG215 stickers, Ø 25.

## Design

![Inside](images/xray.png)

| Topic | Decision |
|---|---|
| Size | **94 × 148 × 48** outside. Wall, lid and bottom plate 3. Vertical edges R10, top edges R4 |
| Material | PLA or PETG. No carbon- or metal-filled filament, it damps NFC |
| Reader | Lengthwise under the lid, antenna to the front, 3 air gap below the lid (for the SIM socket) |
| Reader mount | Screw bosses Ø5.5 from the lid. Pilot hole Ø1.8 (1.6 printed too tight), 3.4 deep: 4.5 screw − 1.6 PCB + 0.5 spare, so the lid stays closed. Two pegs Ø1 in the 16 holes |
| Figure spot | **Flat** lid, marked by a texture of concentric grooves (Ø30 like the base, 0.8 wide, 1.6 pitch, **0.2 deep** = one layer), centred over the antenna. Printed on the bed, the grooves come out matt against the glossy first layer. 3 of lid above the antenna. Tried before: a 0.5 recess (cannot be printed, its floor hangs in the air) and an engraved cross (did not look good) |
| Figures | Mixed. Big figures (foot > 25) get the sticker straight under the foot and are lined up on the grooves. Small figures sit on a base |
| Figure base | **Ø30 × 3**. Underneath: recess Ø27 × 0.6 for the Ø25 sticker (1 mm play for glue, 1.5 rim). One magnet in the centre, in a pocket that opens downwards into the sticker recess (the printer cannot pause reliably). Closed by the printed `magnet_deckel` (flush with the recess floor), then the sticker goes over it. The top stays whole for gluing the figure. The cover carries the pull towards the lid (~2 N) |
| Magnets | **Ø10 × 1** discs, one kind only. **Centring instead of a recess:** one in the base centre, two stacked in the lid under the figure spot (act like one Ø10 × 2; glued in from below into a flat boss Ø14, `LID_MAG_SKIN` = 1 of lid above them). One pair only, so the base turns freely. 2.2 between the magnets |
| Magnet forces | Simulated with magpylib (N38, ±30 %). Held: **~250 g**. While placing, the base is pulled down ~50 g at 5 mm above the lid; it is pulled to the centre from ~8 mm off. For comparison Ø4 × 1.5 (1 / 2 stacked): 75 g, 5 g at 5 mm. Ø10 × 2 on both sides: 460 g, more than the box weighs, so the box would lift with the figure. A thicker `LID_MAG_SKIN` (1.5) brings it down to ~200 g. The plastic over the magnets carries this easily (~0.03 N/mm²) |
| NFC and magnets | Tested with Ø4: 4 magnets right on the antenna centre, tag still read from 2 cm. **Ø10 is more metal right on the sticker: test it** |
| Weight | Pocket on the bottom plate under the volume buttons, outside the antenna area: tray 64 × 38 outside, ~30 cm³ inside, closed by `gewicht_deckel` (glued). Steel washers or steel shot: ~150 g. Sand: only ~45 g. Box without weight: roughly 250–300 g (estimate) |
| Volume buttons | On top in front of the figure, hole centres 45 apart |
| Previous/next | In the side walls, level with the figure, below the PCB. Side tabs turned to front and back so they clear the PCB |
| Button holes | **30.2**, the wall thinned from inside to **2** around each hole (Ø40, room for the side tabs Ø37.5). Found with test print 2: round 1 (28.6–29.4 in 3) too small; round 2 (29.8–31.0, in 3 and in 2): 30.2 in 2 fits |
| Encoder | Flat on the bottom plate, centred under the PCB. Four pads and a corner frame, fixed with adhesive pads (its holes are irregular, so no screws) |
| Opening | Bottom plate with 4× M3 countersunk screws (e.g. M3×8) in corner bosses |
| Feet | 4 shallow recesses (Ø13 × 1) under the bottom plate for adhesive bumpers Ø12. Against sliding when the side buttons are pressed |
| Cable exit | Slot 5.5 wide in the back wall, open at the bottom: lay the cable in, the bottom plate closes it |

### Y splitter and strain relief

- The Y splitter stands on its edge in a channel on the bottom plate, right of the encoder, its Pi end towards the cable slot (x = 26).
- A stop at the back with a notch for the cable (open at the top) takes the pull on the cable. The tapered end seats in the notch.
- A cable tie runs through one of two grooves under the splitter.
- An earlier variant had the splitter loose and a cable-tie post hanging from the lid; dropped in favour of the channel.

![Bottom plate with encoder, weight pocket and Y splitter](images/boden.png)

![End of the channel: stop with the cable notch](images/rinne.png)

**Clearances checked in the model:**
- Cable slot to corner boss: 4.75.
- Channel: 2.1 to the corner boss, 1.4 to the encoder frame.
- Weight pocket: 1.5 to the front corner bosses, 2.4 below the volume button contacts.
- Lid magnet boss: 2 above the PCB.

## Print files

All STLs are already oriented for the bed, no supports needed.

| File | What | Print |
|---|---|---|
| `test1_deckel_platine` | Lid section 66 × 91 with groove texture, magnet boss, 4 screw bosses, 2 pegs | first |
| `test2_buttonloecher` | Holes 29.8 / 30.2 / 30.6 / 31.0 in 3 wall (as the box), sizes engraved | first |
| `test2b_buttonloecher_2mm` | The same holes in 2, in case the latches do not catch behind 3 | first |
| `sockel` | Figure base Ø30 × 3, magnet pocket open towards the sticker recess | top face down |
| `magnet_deckel` | Cover Ø10.2 × 0.6 for the base pocket, one per base | flat, print several |
| `gewicht_deckel` | Cover for the weight pocket | plate down |
| `gehaeuse` | Walls + lid | lid face down |
| `bodenplatte` | Bottom plate with encoder frame, Y-splitter channel, weight pocket, feet recesses | flat |

**Base with magnet:** the pocket (Ø10.4, 1.7 deep) opens into the sticker recess, on the underside.
1. Base upside down. Put one magnet in, **the right way up** (below).
2. Glue `magnet_deckel` in with super glue, flush with the recess floor. Not hot glue: it does not end up flat and the sticker would bulge.
3. Sticker over it, figure on top (before or after, the top is whole).

**Magnet polarity.** All bases must be attracted by the lid, so they are set up against the lid:
1. Glue two magnets (stacked, they align themselves) into the boss under the lid. Their polarity does not matter.
2. Put a magnet on the centre of the grooves on top of the lid; it snaps into the attracting position. Stack more magnets on top of it; each takes the same orientation.
3. For each base, take the top magnet off the stack and **turn it over** before it goes into the pocket of the upside-down base: the face that pointed down towards the lid must face up, out of the opening. Check once with the first base: standing on the lid, it must be pulled down, not pushed away.

The magnets are a swallowing hazard for children: in the base always closed by the glued-in cover **and** the sticker over it; in the lid only from the inside.

When printing the box:
- The side button holes are horizontal circles, so their top may sag a little.
- The R4 edge lies right at the bed.
- For the pegs (Ø1), 0.12–0.16 layers print cleaner. If they break off, the four screws hold the PCB anyway.

## Test plan

**Test 1, reader:**
1. Ferrite sheet on the back of the PCB, PCB screwed to the bosses with the 4 original screws.
   - Do the screws bite without cracking the boss? If not, change the pilot hole Ø1.6.
2. Magnets into the lid boss, reader on the Pi, a base with a sticker and magnet on the grooves.
   - It must be read, centred and slightly off-centre.
   - Is it still read with the Ø10 magnets? Does the base snap to the centre, without lifting the test piece when pulled off?
   - Too strong: `LID_MAG_SKIN` up (1.5). Too weak: a third magnet under the lid stack (2 of room to the PCB).
   - Lifted, playback stops after the debounce.
3. A sticker straight on the lid, as under a big figure.
4. Optional: a steel washer at the front next to the test piece, for a possible weight pocket.

Done so far:
- First test 1 (with the recess): the recess cannot be printed; Ø4 magnets on the antenna do not hurt reading.
- Second test 1 (flat lid): screw pitch off by 0.5 each way, corrected to 66 × 53. Screws bit, but tight: pilot 1.6 → 1.8. Reading and magnets not tested yet.
- Test 2 round 1: holes up to 29.4 too small. Round 2: 30.2 in 2 wall fits.
- The printer cannot pause reliably, so the base pocket is open now, towards the sticker recess.
- Bottom plate printed: fits, no change.

**Test 2, buttons:** which hole holds a button firmly, with the latches catching behind the edge?

Feed the results back into `model.py`: `SCREW_PILOT`, `HOLE_BTN`, `LID_MAG_SKIN`.

## Open

- **Results** of the new test 1 (screws, centring with the magnets) and test 2.
- **Weight:** steel in the pocket is ~30 mm below and in front of the antenna, behind the ferrite; check reading once with washers next to the test piece.
- The bumper diameter, if the bumpers bought differ from Ø12.
