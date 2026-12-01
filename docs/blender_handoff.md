# Blender handoff — head/neck mechanics v2

Paste this into the Blender agent session. Everything below was measured on this Mac
(Blender 5.1.2, `/Applications/Blender.app/Contents/MacOS/Blender`), not estimated.

## Goal

Create a **new `.blend`** that contains **only** the already-printed geometry:

1. `mask` — the face shell
2. `brain` — the brain/camera housing
3. `EyeR_Front` + `EyeR_Back` — the right eye module (left eye will be mirrored from it)

Preserve the **physical size of the printed parts**. No rescaling, no remodelling of these
meshes. Then the head/neck mechanism is modelled around these three references.

## Source files (read-only — do not edit)

```
ELBER_2_Eyes_Socket_eye40_cam.blend        (newest, Nov 11 14:01)
ELBER_2_Eyes_Socket_camera_brain_fit.blend (Nov 10 23:48)
```

Both contain objects literally named `mask`, `brain`, `EyeR_Front`, `EyeR_Back`,
`EyeL_Front`, `EyeL_Back`, plus a `mouth` (986k verts / 1.98M faces — exclude unless asked).

## Measured dimensions

| Object | Blend | Object dims (mm) | Object scale | Implied mesh size |
|---|---|---|---|---|
| `mask` | eye40_cam | 114.02 × 53.66 × 113.64 | check | — |
| `mask` | camera_brain_fit | 127.48 × 60.00 × 127.06 | check | — |
| `brain` | eye40_cam | 109.40 × 104.56 × 135.63 | 1.164 × | — |
| `brain` | camera_brain_fit | 93.98 × 89.82 × 116.50 | 1.000 | — |
| `EyeR_Front` | eye40_cam | 40.00 × 19.43 × 39.96 | 2.509 × | ≈15.94 × 7.74 × 15.93 |
| `EyeR_Back` | eye40_cam | 40.15 × 20.07 × 40.15 | 2.509 × | ≈16.00 × 8.00 × 16.00 |

Printed STLs (`WIP/hardware/mechanical/`), measured triangle bounds:

| STL | Dims (mm) |
|---|---|
| `EyeR_Front.stl` | 15.94 × 8.00 × 15.92 |
| `EyeR_Back.stl` | 16.00 × 16.00 × 16.00 |
| `head_with_sockets.stl` | 62.19 × 59.44 × 77.10 |
| `neck.stl` | 48.00 × 34.00 × 24.50 |
| `u_mount.stl` | 50.00 × 30.00 × 40.00 |

## STOP — confirm scale with the user first

The blend's eye parts are **2.5× the printed eye STL**: `EyeR_Front` is 40.00 mm at scale
2.509, whose mesh is 15.94 mm. So either

- **(A)** the 15.94 mm STL is what was printed → new file must use mesh data at scale 1.0; or
- **(B)** the 2.5× version was printed → new file must bake 2.509 into the mesh.

The `mask` is also inconsistent between the two blends (114 vs 127 mm wide) and neither
matches `head_with_sockets.stl` (62 mm) by a uniform factor. **Ask the user which physical
size was printed before copying anything.** Do not assume.

## Steps once confirmed

1. Open both candidate blends headless, log every mesh's world dimensions and scale factors.
2. Duplicate only `mask`, `brain`, `EyeR_Front`, `EyeR_Back` from the confirmed source into a
   fresh file; **apply transforms** so the objects carry scale 1.0 at the printed size.
3. Set scene units to millimetres: `system = METRIC`, **`scale_length = 0.001`** (so 1 BU = 1 mm),
   `length_unit = MILLIMETERS`. Warning: `scale_length = 1.0` is semantically 1000× off — it
   makes a 114 BU mask display as 114,000 mm. The source blends use 0.001.
4. Set the world origin at the **neck base centre, Z = 0**, +Z up, +Y forward (face direction).
   Place an Empty at the pan axis (vertical, through the origin) and one at the tilt axis
   (ear to ear), and report both axis positions.
5. Mirror `EyeR_*` → `EyeL_*` across X, keeping them as separate objects.
6. Save as `ELBER_MECH_v2.blend` in the project root.
7. Report back: object list with world dimensions, axis positions, and confirmation that
   every printed part's size matches the measurement table above.

## Then, and only then, model the mechanism

Reference: `WIP/docs/mechanical_reference.md` (five constraints + per-part checklist).
Visual plates: `flow_out/endoskeleton/scene-11.jpeg` (side master),
`flow_out/endoskeleton/scene-15.jpeg` (top, preferred over scene-16).

Five constraints:

1. Skull shell bolted to the **moving tilt cradle** via a rear flange, 4 × M3 socket screws.
2. Tilt axis **ear to ear** — servo horn on one cradle arm, flanged bearing idler on the other.
3. Pan axis **vertical** — servo inside the base tube, **hollow shaft**, wiring loom inside the bore.
4. Two eye apertures cut through the face, aligned to the lenses with clearance at full travel.
5. Boards (PCA9685 + Wemos) positioned clear of the neck sweep.

Open decisions to settle with the user, not to guess:

- Board location: behind the outer shell (side plate) vs inside the cranium (top plate).
- Cable route: continuous bore + grommet, cut as a Boolean, not modelled as a curve.
- Pan armature: shaft, bearing and horn are absent from every reference — model explicitly.
- Front view: two generated attempts are geometrically false; build it in Blender from
  side + top, not from an image.

## Hard rules

- Do **not** rescale `mask`, `brain`, or the eye parts.
- Do **not** remodel or decimate the printed geometry.
- Do **not** import the Flow concept renders as meshes — they are reference plates only.
- Do **not** include `mouth` (986k verts) unless the user confirms it is part of the mask.
- Keep the source blends untouched; all work happens in the new file.
