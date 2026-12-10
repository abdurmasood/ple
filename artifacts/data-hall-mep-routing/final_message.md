Delivered the coordinated IFC4 data hall model and generator for Meridian Data Center Phase 1 — Data Hall 1 (`hall_seed000_d000`):

### Deliverables
- **`output/solution.py`** — Self-contained, deterministic Python script using `ifcopenshell==0.8.4` and `numpy` only (no PNG reads, ~2.3 s runtime). Writes the IFC4 model to `sys.argv[1]` (default `output/model.ifc`) and writes the drawing-note reconciliation log alongside it.
- **`output/model.ifc`** — Validated IFC4 model (millimetre project units, 2D profile points only, 0 errors/warnings under `ifcopenshell.validate(..., express_rules=True)`).
- **`output/reconciliation.json`** — Drawing-note reconciliation log documenting numeric dimensions, clearances, elevations, and spacing rules extracted across all seven sheets (`A-101`, `A-301`, `A-601`, `A-602`, `M-101`, `E-101`, `F-101`).

### Model & Routing Summary
- **Background fit-out (reconciled to the millimetre)**:
  - **Access floor** (`IfcSlab` / `FLOOR`): `27000 × 21000 × 35 mm` (`z = -35..0 mm`).
  - **Structural columns** (6 × `IfcColumn`): `600 × 600 × 3600 mm` at Grids `A/B/C` (`x = 8400, 16800, 25200`) × `1/2` (`y = 8400, 16800`).
  - **Cabinets** (128 × `IfcFurniture` / `USERDEFINED` / `"Rack"`): 119 `C1` (`600 × 1200 × 2000`) + 9 `N1` (`800 × 1200 × 2000`) across Rows A–F with exact accumulated bay sequences, cross-aisle east edge at `x = 11400 mm`, and facing rotations about footprint centres.
  - **CRAHs** (22 × `IfcUnitaryEquipment` / `AIRHANDLER`): 4 perimeter (`CRAH-01..04` at `B01, P01, AC01, AQ01`, `1200 × 900 × 2000`) + 18 in-row (`CRAH-A01..F03`, `600 × 1200 × 2000`).
  - **PDUs** (6 × `IfcElectricDistributionBoard` / `DISTRIBUTIONBOARD`): `PDU-01..06` (`762 × 813 × 1959`, 225 kVA), 1800 mm east of each served row's east end with front flush to the served row (`4238 mm` clearance from `PDU-06` to east wall).
  - **Cold-aisle containment**: `CAC-BC` and `CAC-DE` (4 roof panels `IfcCovering` at `z = 2000..2055.5 mm`, width `1400 mm`; 8 end doors `IfcDoor`, `60 × 1200 × 2055.5 mm`, flush with 0 mm overlap).
  - **Sprinklers** (79 × `IfcFireSuppressionTerminal` / `SPRINKLER`): 63 ceiling pendent heads (deflector `+3574.6 mm`, relocated clear at `COL-B2` and `COL-C2`) + 16 in-aisle pendent heads beneath `CAC-BC`/`CAC-DE` roofs (deflector `+1890 mm`).
- **Coordinated MEP routing (total length = `213.487 m`, zero clashes, 100% code-compliant)**:
  - **Power Busway (`BW-1`, `128 × 147 mm`, `IfcCableSegment` / `BUSBARSEGMENT`)**: Overhead at `z = 2720 mm` (`2646.5..2793.5 mm`, headroom `≥ 2600 mm`, `781.1 mm` clear below ceiling deflectors `>> 460 mm`), west trunk at `x = 1350 mm` + 3 shared hot-aisle branches (`y = 4500, 9900, 15300`), length `62.372 m`, with 42 `BuswaySupport` proxies (`≤ 1500 mm` spacing, `z ≥ 2621.5 mm`).
  - **Telecom Cable Tray (`CT-1`, `683 × 127 mm`, `IfcCableCarrierSegment` / `CABLELADDERSEGMENT`)**: Under-floor plenum at `z = -200 mm` (`-263.5..-136.5 mm`, `101.5 mm` clear below panel underside `> 20 mm`), vertical separation from busway `2783.0 mm >> 300 mm`, length `61.817 m`.
  - **Chilled-Water Pipe (`CHW-1`, DN100, insulated OD `168.3 mm`, `IfcPipeSegment` / `RIGIDSEGMENT`)**: Under-floor plenum at `z = -600 mm` (`-684.15..-515.85 mm`), completely outside PDU dedicated electrical spaces, serving all 6 rows (≥ 90% length coverage) and reaching within `≤ 1328 mm` (2D) of all 22 CRAHs including perimeter units, length `89.298 m`.

### Verification Performed
- `ifcopenshell.validate(..., express_rules=True)`: 0 errors, 0 warnings.
- All-pairs 3D world-coordinate solid clash check across all 312 physical products: **0 clashes** (> 0.1 mm), including with an additional +25.4 mm radial pipe buffer.
- Connectivity & coverage verified for all 3 networks (1 component each reaching `(0, 9900)`, ≥ 90.0% row length coverage, all 22 CRAHs served).
- Determinism verified across consecutive runs (byte-for-byte identical IFC4 body).