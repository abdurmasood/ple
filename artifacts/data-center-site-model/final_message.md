Delivered the IFC4 BIM site model at `submission/model.ifc` (166 STEP entities, SI metres, validated with `inspect_cad` / IfcOpenShell and independent round-trip geometric, acoustic, visibility, phasing, and network verification).

### Campus Layout & Massing (`IfcBuilding` solids + `IfcBuildingStorey` + `DCD_Layout`)

| ID | Type | Phase | Footprint (m) | Area (m²) | Storeys (elev, m) | Height (m) | GFA (m²) |
|---|---|---:|---|---:|---|---:|---:|
| `DH_P1` | `data_hall` | 1 | `[100, 180] × [20, 77]` (south) | 4,560 | 2 (`0.0`, `5.0`) | 10.0 | 9,120 |
| `DH_P2` | `data_hall` | 2 | `[98, 178] × [195, 252]` (north) | 4,560 | 2 (`0.0`, `5.0`) | 10.0 | 9,120 |
| `SUB` | `substation` | 1 | `[192, 216] × [170, 214]` | 1,056 | 1 (`0.0`) | 5.4 | 1,056 |
| `CTP` | `cooling_plant` | 1 | `[220, 248] × [184, 214]` | 840 | 1 (`0.0`) | 3.5 | 840 |
| `GEN` | `generator_yard` | 1 | `[270, 296] × [234, 256]` | 572 | 1 (`0.0`) | 3.5 | 572 |
| `BRM` | `berm` | 1 | L-shaped SW wrap around `GEN`: `(258,225)-(300,225)-(300,230)-(266,230)-(266,260)-(258,260)` | 450 | 1 (`0.0`) | 5.4 | 450 |
| `RET` | `stormwater_retention` | 1 | `[18, 84] × [20, 54]` (extruded `z ∈ [-0.3, 0.0]`) | 2,244 | 1 (`0.0`) | 0.0 | 2,244 |

### Networks & Connectivity Graph (`DCD_Networks` on `IfcSite`)
- **Road network (`width_m = 6.0`)**: Single entrance on the south frontage at `(186, 0)`, running continuously north through the central upland corridor between `WET1` and `WET2`:
  - `ROAD_P1` (Phase 1): `(186, 0) → (186, 220) → (266, 220)` (300.0 m)
  - `ROAD_P2` (Phase 2): `(186, 220) → (186, 228)` (8.0 m)
- **MV power network (`width_m = 0.0`)**: Joined at a common bus `(216.5, 169.0)` outside `SUB` (strictly disjoint from all building footprints and both wetlands):
  - `MV_UTIL_P1` (Phase 1): `(320, 195) → (216.5, 169.0)` (106.7 m)
  - `MV_DH1_P1` (Phase 1): `(216.5, 169.0) → (202.0, 161.5) → (180.5, 77.0)` (103.5 m)
  - `MV_DH2_P2` (Phase 2): `(216.5, 169.0) → (190.0, 169.0) → (178.5, 195.0)` (54.9 m)
- **Graph**: Includes all 7 buildings plus `GATE` and `UTILITY_POWER`, with typed `utility_feed`, `power_feed`, and `vehicle_access` edges referencing their respective networks.

### Verified Compliance Summary (Phase 1 Standalone & Full Build-Out)
- **Setbacks & Coverage**: All non-exempt buildings ≥ 20 m from lot lines (≥ 18 m req); coverage 7.84% (P1) / 12.93% (Full) vs 15.1% cap; data-hall aspect ratio 1.40 ≤ 2.5, floor-to-floor 5.0 m ∈ `[3.2, 5.5]`, heights ≤ 10.0 m ≤ 13.8 m.
- **Wetlands & Stormwater**: All buildings ≥ 10.0 m from `WET1`/`WET2` (≥ 8 m req); road centerlines ≥ 14.0 m (paved edges ≥ 11.0 m) from wetlands; `RET` area 2,244 m² exceeds 11.8% impervious requirement (1,585.4 m² std / 1,638.5 m² incl. berm).
- **Fire Access & Hazard Separation**: Max apparatus road distance 14.56 m (≤ 18 m req); minimum `GEN`-to-occupied separation 29.73 m (≥ 28 m req).
- **Noise & 3D Visual Screening**: Cumulative noise at `R1` is 36.64 dB(A) (P1) / 37.11 dB(A) (Full) and at `R2` is 38.79 dB(A) (P1) / 38.80 dB(A) (Full), all well below 42.35 dB(A). `BRM` alone fully blocks all corners and top elevation (`z = 3.5 m`) of `GEN` from both `R1` and `R2` (`z = 1.7 m`) with ≥ 1.96 m vertical clearance.
- **Design-to-Cost Objective (`1.0 × MV + 0.3 × Road`)**:
  - Phase 1: `210.23 + 0.3 × 300.00 = 300.23` (≤ 314 cap)
  - Full build-out: `265.16 + 0.3 × 308.00 = 357.56` (≤ 473 cap; below reference cost 454.7)