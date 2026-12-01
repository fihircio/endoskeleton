# Head / neck mechanism — modelling notes

Reference plates for modelling the head mechanics in Blender. Generated with Flow
(Nano Banana), each plate checked by Gemini for mechanical correctness, so the
pass/fail column below is evidence, not intent.

| Plate | View | Status |
|---|---|---|
| `flow_out/endoskeleton/scene-11.jpeg` | Side profile, cutaway | **Master.** Yoke, bearing, bore correct. Cable still loops outside. |
| `flow_out/endoskeleton/scene-15.jpeg` | Top plan, roof removed | **Top-view reference.** Flattest projection; both eye modules and the bore unobstructed; horn vs bearing clearly distinct. |
| `flow_out/endoskeleton/scene-16.jpeg` | Top plan, roof removed | Alternate. Similar content but shows foreshortening and the eye barrels are partly hidden behind the forehead rim. |
| `flow_out/endoskeleton/scene-04.jpeg` | 3/4 cutaway | Concept direction only. |
| `flow_out/endoskeleton/scene-02.jpeg` | Exploded stack | Part order only; axes are wrong. |
| `flow_out/endoskeleton/scene-13/14.jpeg` | Front elevations | **Not usable.** Rear-mounted parts collapse onto the side face. |

Front elevations cannot be trusted: the model consistently pastes rear-mounted
parts (yoke, flange, board shelf, cable) onto the temple instead of placing them
behind the face. Model the front orthogonally in Blender from the side + top
plates instead of from a generated front view.

## Assembly pose (as built in `ELBER_MECH_v4.blend`)

The source blends are all study layouts, not assemblies, so the stack below is an
assumption set — correct these numbers rather than the geometry when it is wrong.

| Part | Y range after assembly | Change from source |
|---|---|---|
| `mask` | −87.0 … −33.3 | +39.5 mm, seated on the cranium front rim |
| `EyeR_Front` / `EyeL_Front` | −72.8 … −53.4 | −28.0 mm, touching the mask back face |
| `EyeR_Back` / `EyeL_Back` | −53.4 … −33.3 | −28.0 mm |
| `brain` | −33.3 … 71.2 | −141.8 mm, front meets the eye back |

So the head tiles continuously: face → eye module → cranium. Left eye is a mirror of
the right eye (`EyeL_*`), normals recalculated.

## Servo inventory (imported from `ELBER_2_Eyes_Socket_eye40_cam.blend`, true world positions)

Seven SG90-class units already placed in the source design, all inside the cranium cavity
(shifted −28 mm in Y with the eye modules):

| Object | Size (mm) | X | Y | Z |
|---|---|---|---|---|
| `PanServo L/R` | 12.2 × 23 × 29 | ±3.9…±16.1 | −21.5…1.5 | 55.5…84.5 |
| `TiltServo L/R` | 12.2 × 23 × 29 | ±16.9…±29.1 | −22.5…0.5 | 49.5…78.5 |
| `LidServo L/R` | 12.2 × 23 × 29 | ±17.5…±29.7 | −30.5…−7.5 | 77.5…106.5 |
| `SG90 jaw servo` | 12.2 × 29 × 23 | 18.0…30.2 | −16.5…12.5 | 45.5…68.5 |

Plus brackets, mount ears, output bosses, horns, pushrods and jaw hinge parts (29 objects total).

Known clashes, resolved and unresolved:

- `LidServo L/R` vs the eye bulkhead — **fixed**: bulkhead thinned to 2 mm at Y −33.3…−31.3.
- `TiltServo L` vs `LidServo L` — 11.6 × 15 × 1.0 mm in the source design, still present.
- `TiltServo L` vs jaw servo — 11.1 × 17 × 19 mm in the source design, still present.

Both remaining clashes come from the source blend, so confirm against the real printed
assembly before treating them as errors.

**Neck servo (MG995) is not in any source file.** 40 × 20 × 37 mm does not fit the Ø36 base
tube. Option A (flat under the head, 90° bevel gears) was rejected — printed bevel teeth are
weak and need tight centre distances. **Option B chosen and modelled in `ELBER_MECH_v7.blend`**:

| Part | Placement |
|---|---|
| `BLOCKOUT_mg995_body` | 20 × 40 × 37, X 26…46, Y −48…−8, Z −70…−33 (standing vertically beside the column) |
| `BLOCKOUT_mg995_bracket_base` | under the servo, ties it to the column |
| `BLOCKOUT_mg995_bracket_side` | ties the servo to the column wall |
| `BLOCKOUT_gear_servo` | 12-tooth pinion Ø24, Z −30…−26, at (36, −28) |
| `BLOCKOUT_gear_pan` | 24-tooth gear Ø48, Z −30…−26, at (0, −28), hub bored to Ø26 |

Parallel-axis drive, 2:1 reduction, axes 36 mm apart (12 + 24 = tangent), both gears on the
same Z plane. 3 mm clearance between the pinion and the servo case top. The cradle base is
bored Ø16 on the pan axis so the hollow shaft's bore continues into the head for the loom.

Not yet modelled on this drive: bearing seats in the collar, horn splines, M3 clearance holes,
the bore grommet, and the servo cable exit.



| Anchor | Value |
|---|---|
| Pan axis | vertical at X 0, Y −28 |
| Tilt axis | X direction at Y −28, Z 89.85 (eye centre) |
| Pan base tube | Ø36/Ø28, Z −78 … −18 |
| Bearing collar | Ø44 × 6, Z −18 … −12 |
| Hollow pan shaft | Ø26/Ø16, Z −12 … 0 |
| Cradle base | 140 × 30 × 6, Z 0 … 6 |
| Cradle arms | X ±61 … ±67, Y −40 … −16, Z 6 … 96 (outside the head) |
| Tilt axle | Ø8 along X, ±70, at Y −28, Z 89.85 |
| Bearing cups | Ø18 × 8 at X ±61 … ±69 |

Nothing in the gimbal now intersects the head. Eyes are still **unmounted** and the
shell is not yet tied to the tilt axle — that bracket work is the next detail stage.

## The five constraints

1. **Skull bolted to the moving tilt cradle.** A rectangular flange on the rear
   interior of the shell, four M3 socket screws into the cradle's face plate.
   The cradle is the only link between shell and neck; the shell must not touch
   the static base.
2. **Tilt axis is ear-to-ear** (left–right, X). Servo output horn on one cradle
   arm, flanged ball bearing idler on the other. Not front-to-back (that would
   be roll).
3. **Pan axis is vertical** (Z), servo housed inside the base tube, driving a
   **hollow** shaft; the wiring loom runs inside that bore, not through the
   neck wall and not looping over the ear.
4. **Eye apertures** are cut through the face and aligned with the two lenses,
   with clearance through full pan/tilt travel.
5. **Boards clear of the neck sweep.** PCA9685 + Wemos mounted so they cannot
   collide with the neck during pan.

## Open decisions to settle in Blender

- **Board location — DECIDED: inside the cranium.** A rear interior shelf (Y 30…66, Z 24…28)
  supported by two rails that run forward into the eye bulkhead, plus two posts seated on the
  cranium floor (Z 9.6). Rationale: constraint 3 requires the loom to travel *inside* the hollow
  pan shaft, which only works if the boards terminate inside the cavity; an external rear shelf
  would force the cable outside the shell.
- **Cable route.** Every plate approximates it. The real answer is a continuous
  bore with a grommet; do it as a Boolean cut, not as a modelled curve.
- **Pan servo armature.** No plate shows shaft coupling or a bearing at the
  pan joint. Model shaft + bearing + horn explicitly.
- **Bore continuity.** Both plates show the bore, none shows its wall thickness.

## What to model against

Dimensions come from the existing STLs, not from the images:

- `WIP/hardware/mechanical/neck.stl`
- `WIP/hardware/mechanical/u_mount.stl`
- `WIP/hardware/mechanical/head_with_sockets.stl`
- `WIP/hardware/mechanical/EyeL_Front.stl`, `EyeR_Front.stl`, `EyeL_Back.stl`, `EyeR_Back.stl`

Joint limits and channels come from the firmware, not the images:

| Joint | Channel | Type | Range (rad) |
|---|---|---|---|
| `left_neck_pan` | 1 | continuous rotation | 0.00 – 3.14 |
| `up_neck_tilt` | 4 | positional | 0.35 – 2.79 |

## Per-part checklist

| Part | Requirement | Evidence |
|---|---|---|
| Skull shell | Rear flange, 4 × M3, bolted to cradle | side, top |
| Tilt cradle | U shape, shaft ear-to-ear, horn + bearing | side, top |
| Head socket plate | Carries both camera modules | side, top |
| Eye modules | Lens behind aperture, clearance at travel | top |
| Pan shaft | Hollow, bearing collar, loom inside bore | side, top |
| Base tube | Pan servo inside, flanged bottom | side |
| Board shelf | Flat, horizontal, clear of neck sweep | top |
