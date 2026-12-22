# Curatorium shared widgets — version 2

In a response, emit a fenced `widget` block containing JSON:
```widget
{"path":"/shared/conversation/1/workspace/example.json","data":{"slope":2}}
```
Definition and optional WASM paths must be absolute /shared paths without
directory or symlink traversal. Widgets reload after execution events and
conversation opening; unchanged definitions preserve local state. Use unique
paths to preserve old behavior.

A v2 definition contains:
```json
{
  "version":2,
  "state":[{"id":"slope","value":1},{"id":"y5","value":5}],
  "wasm":"/shared/conversation/1/workspace/line.wasm",
  "export":"compute",
  "writeback":["y5"],
  "layout":{"type":"column","children":[
    {"type":"range","id":"slope","label":"Slope","min":-2,"max":2,"step":0.1},
    {"type":"graph","label":"y = mx","xMin":0,"xMax":5,"yMin":-10,"yMax":10,
     "series":[{"color":"#2563eb","points":[{"x":0,"y":0},{"x":5,"y":{"ref":"y5"}}]}]},
    {"type":"output","label":"y(5)","ref":"y5","format":".2f"}
  ]}
}
```
The data object may override numeric initial values by ID. Inputs without a
state entry may declare a numeric value themselves; they are appended in
layout traversal order. Prefer declaring all state explicitly. All state is
local to a single mounted component. Numeric references have the exact shape
{"ref":"state-id"}. Literal coordinates are numbers.

## Components
Unknown node attributes and invalid references are rejected. Use only the
fields documented below.
- column, row, grid: children array; grid also accepts integer columns (default
  3). Layout is provided by the application, not arbitrary CSS or HTML.
- text: text (plain literal text).
- number: id, label, numeric value if not in state; optional min/max/step.
- range: id, label, numeric value if not in state, min/max/step; optional
  format for the displayed value (same as output).
- checkbox: id, label, initial number 0 or 1; writes 0 or 1.
- color: id, label, initial packed RGB integer 0..16777215, changes write packed
  RGB. Native graphical color selection (a convenience input, not needed for
  a custom picker). For an independently implemented color picker, use the
  framebuffer component and WASM as shown below.
- button: label and numeric action. Calls WASM with action as last argument.
- output: label and ref (state) or index (zero-based WASM result index).
  Optional format string changes only the displayed text, not numeric state,
  WASM arguments or results. Omitted format uses ordinary numeric text.
  Examples: ".2f" fixed decimal (3.14159 → 3.14), ".3g" significant digits
  (3.14159 → 3.14), ".2e" scientific (314 → 3.14e+2), ".1%" percentage
  (0.125 → 12.5%), "d" truncated decimal integer, "x"/"X" hexadecimal
  (255 → ff/FF). The precision follows JavaScript Number formatting
  (0–100 digits; 1–100 for significant digits).
- graph: label, xMin/xMax/yMin/yMax and series array. Each series has points
  [{x:number or ref,y:number or ref},...] and optional color "#rrggbb".
- canvas: same coordinate bounds. shapes array with type polygon, line or
  points, points array, optional color, optional draggable:true. A draggable
  vertex must reference a state coordinate; it can update both x and y
  independently. Updates invoke WASM. Literal coordinates cannot be moved.
- framebuffer: version 2, WASM required. id (unique among framebuffers),
  width and height (positive integer logical pixel dimensions), offset
  (nonnegative byte offset into exported memory; default 0; or a string
  naming an exported zero-argument function or numeric WebAssembly global
  returning the offset). Optional label. Optional pointer object
  {"x":"state-id","y":"state-id","pressed":"state-id"} maps physical pointer
  coordinates and press state to distinct declared numeric states.
  Multiple framebuffers can display different regions of the same memory.
- view: version 2. A generic styled display tree, either `content` (a
  literal tree) or `id`, `offset`, `length` (a tree produced by WASM).
  The tree can include text runs, layouts, and action buttons. See below.

## WASM ABI
Optional. Use an ordinary WebAssembly module with **no imports**, not WASI,
JavaScript or Emscripten host APIs. The default exported function is compute.
Inputs are numbers in declared state order, then any appended inputs, then
the action number (0 on initial load and normal input updates). Use f64
parameters and results (or i32 where integer math is intended). Return one
finite number or a WebAssembly multi-value tuple of finite numbers. A module
with framebuffer or view outputs may also return no numeric values (void). Use
writeback to map return slots to state IDs; other outputs can reference
result indices. Omit writeback to avoid changing controls. Sequential calls
are handled by a dedicated worker. State changes on normal input use action
0; use distinct nonzero numbers for buttons. The user can stop calculation.
A definition or module update terminates the old worker.

### Framebuffer and pointer ABI

The module exports its WebAssembly memory under the name `memory`. Each
framebuffer contains width × height × 4 consecutive bytes, RGBA8, in
row-major order: R, G, B, A, each 0–255. Origin is the top-left pixel.
The host invokes compute on initial load and after input, then checks each
requested range against the actual allocated memory, copies only that
region, and transfers the independent ArrayBuffer from its Worker to
the renderer. It is not necessary to return pixel values individually.
Dimensions must be positive safe integers; bytes must fit exported memory
and browser canvas capabilities. Invalid regions produce an error.

The optional pointer binding is independent of drawing. After pointer-down,
the host captures that pointer and updates x and y in logical pixel
coordinates, clamped to 0..width-1 and 0..height-1. It also sets pressed to
1 (if specified). Drag moves update coordinates. Release sets pressed to 0;
cancel/lost capture clears pressed without changing the position. All
invoke compute with action 0. Continuous input may be coalesced while a
calculation is running, but down/up/cancel transitions are delivered in
order. No browser objects or host APIs are passed to WASM. Draw gradients, markers
and shapes in the pixels, or use SVG canvas for declarative vertices.

### Structured text/view ABI

A view is a tree of plain presentation data, not HTML or Markdown. Nodes:
- `text`: text string, preserves whitespace/newlines; use inline for colored runs.
- `inline`: children of type text or inline, flowing on the same line.
- `column`, `row`, `grid`: children (any view nodes); grid optionally has
  positive integer columns (default 3), row wraps on narrow screens.
- `button`: label, finite nonzero numeric action (compute's last argument),
  optional disabled boolean. The next view after compute can change the text,
  layout and actions. Buttons require WASM and are disabled while calculating.

Each node optionally has a style object. Supported attributes:
`color`, `background`, `borderColor` are #RRGGBB or #RRGGBBAA;
`weight`: normal/bold; `font`: body/mono; `size`: small/normal/large;
`align`: start/center/end (text alignment); `italic`: boolean;
`padding` and `gap`: none/small/medium (application spacing tokens).
Styles inherit where native text styles inherit. Unknown attributes or nodes
are errors. No CSS strings, HTML, links, event handlers or host operations.

A static view has the form {"type":"view","content":<tree>}. No WASM
is required for static text. A dynamic view has the form
{"type":"view","id":"scene","offset":"view_offset","length":"view_length"}.
Declare distinct IDs for dynamic views. The module exports memory; offset
(default 0) and length are byte integers or names of exported zero-argument
functions/numeric globals. Each region contains exactly one UTF-8 JSON tree
(no terminator). After compute the Worker resolves both values, checks the
allocated memory bounds, decodes and parses JSON, and sends plain data.
The renderer validates every node and style and renders with React; text is
always literal. A memory region or tree error is displayed within the widget.
WASM can keep state in memory/globals and emit a new tree after each action.

For the line graph above, an example WAT is:
```wat
(module
  (func (export "compute") (param f64 f64 f64) (result f64)
    local.get 0
    f64.const 5
    f64.mul))
```
Compile with the initial Python runtime's WABT toolchain:
```sh
wat2wasm line.wat -o line.wasm
```

For more complex widgets the runtime also includes Clang/LLD, Rust/Cargo and
the Rust standard library for `wasm32-unknown-unknown`. Use plain WASM,
not WASI or wasm-bindgen; the browser still rejects every host import.
A C module with a named compute function can be compiled without libc:
```sh
clang --target=wasm32-unknown-unknown -O2 -nostdlib \
  -Wl,--no-entry -Wl,--export=compute -Wl,--export-memory widget.c -o widget.wasm
```

Rust supports ordinary String, format!, collections and UTF-8 handling.
For example, a dynamic text view using the structured view ABI:
```rust
use std::cell::RefCell;

thread_local! {
    static VIEW: RefCell<String> = RefCell::new(String::new());
}

#[no_mangle]
pub extern "C" fn compute(value: f64, _action: f64) {
    VIEW.with(|view| {
        *view.borrow_mut() =
            format!(r#"{{"type":"text","text":"値: {value:.2}"}}"#);
    });
}

#[no_mangle]
pub extern "C" fn view_offset() -> u32 {
    VIEW.with(|view| view.borrow().as_ptr() as u32)
}

#[no_mangle]
pub extern "C" fn view_length() -> u32 {
    VIEW.with(|view| view.borrow().len() as u32)
}
```
```sh
rustc --edition=2021 --target wasm32-unknown-unknown --crate-type cdylib \
  -C panic=abort -C linker=wasm-ld -C link-arg=--export-memory \
  -O widget.rs -o widget.wasm
wasm-objdump -x widget.wasm
```
The generated module must have no imports and must export compute, memory,
view_offset and view_length. Use the following view definition (the data is
read as UTF-8 JSON, so escape arbitrary text correctly):
```json
{"version":2,"state":[{"id":"value","value":3.14159}],
 "wasm":"/shared/conversation/1/workspace/widget.wasm",
 "layout":{"type":"view","id":"result","offset":"view_offset","length":"view_length"}}
```
Cargo can use the same target with local dependencies. Use /data for Cargo
home and target directories that require executable host build artifacts:
```sh
CARGO_HOME=/data/.cargo CARGO_TARGET_DIR=/data/target \
  CARGO_TARGET_WASM32_UNKNOWN_UNKNOWN_LINKER=wasm-ld \
  cargo build --release --target wasm32-unknown-unknown
```
Use a cdylib crate and panic=abort in the release profile. Copy the resulting
WASM and definition to /shared/workspace.

## Examples

Colored file diff: compute in the task or WASM (not the host), then emit
styled text runs, e.g.:
```json
{"version":2,"layout":{"type":"view","content":{"type":"column",
 "style":{"font":"mono","gap":"none"},"children":[
 {"type":"text","text":"  a"},
 {"type":"text","text":"- b","style":{"color":"#a12233","background":"#ffedf0"}},
 {"type":"inline","style":{"color":"#09664f","background":"#e6f6ed"},"children":[
  {"type":"text","text":"+ "},{"type":"text","text":"c","style":{"weight":"bold"}}]}
]}}}
```

Interactive novel: WASM chooses the scene. Generate a WAT module using Python:
```python
import json
from pathlib import Path
def text(s): return {"type":"text","text":s}
def button(s,a): return {"type":"button","label":s,"action":a}
def column(*nodes): return {"type":"column","children":nodes}
scenes = [column(text("Crossroads"),button("Enter forest",1)),
          column(text("You find a cabin."),button("Return",2))]
data = [json.dumps(s,ensure_ascii=False).encode() for s in scenes]
n,m = map(len,data)
def wat_bytes(b): return ''.join(f"\\{x:02x}" for x in b)
Path("novel.wat").write_text(f"""
(module
  (memory (export "memory") 1)
  (global $scene (mut i32) (i32.const 0))
  (data (i32.const 0) "{wat_bytes(data[0])}")
  (data (i32.const {n}) "{wat_bytes(data[1])}")
  (func (export "compute") (param $action i32)
    (if (i32.eq (local.get $action) (i32.const 1))
      (then (global.set $scene (i32.const 1))))
    (if (i32.eq (local.get $action) (i32.const 2))
      (then (global.set $scene (i32.const 0)))))
  (func (export "offset") (result i32)
    (if (result i32) (global.get $scene)
      (then (i32.const {n})) (else (i32.const 0))))
  (func (export "length") (result i32)
    (if (result i32) (global.get $scene)
      (then (i32.const {m})) (else (i32.const {n})))))
""")
```
Compile the WAT and place novel.wasm and the definition in /shared/workspace:
```json
{"version":2,"wasm":"/shared/conversation/1/workspace/novel.wasm",
 "layout":{"type":"view","id":"scene","offset":"offset","length":"length"}}
```
The view can coexist with framebuffers, plots, inputs and numeric outputs in
the outer layout.

Calculator: create a state entry for the display, accumulator and operator.
Use an output with ref:"display", followed by a grid with columns:4
containing buttons labelled 0 through 9, +, −, ×, ÷, = and C. Give each
button a distinct numeric action. WASM receives the state and action and
returns the new display, accumulator and operator as three f64 results;
writeback:["display","accumulator","operator"]. Distinguish entry vs previous
operation using another numeric state if needed. There is no interpreter of
user-supplied expressions; calculate in WASM.

Quadrilateral with draggable vertices: declare x1,y1,...,x4,y4 and count.
Use a canvas with a polygon shape containing four points with x/y refs
and draggable:true. Add a points shape with literal coordinates for points
to count. In WASM, use the ray-crossing point-in-polygon test against the
four current vertices for each point, return count and map it through
writeback:["count"]. Use output ref:"count". The graph and polygon rendering
are declarative, and WASM performs the geometry only.

Custom RGB picker (not a native color input). The WASM draws a red/green
plane with adjustable blue, a crosshair at the selected pixel, and a
separate selected-color swatch. The pointer directly moves the crosshair.

```json
{
  "version":2,
  "state":[{"id":"x","value":0},{"id":"y","value":0},{"id":"pressed","value":0},{"id":"blue","value":128}],
  "wasm":"/shared/conversation/1/workspace/color-picker.wasm",
  "layout":{"type":"column","children":[
    {"type":"framebuffer","id":"plane","label":"Color plane","width":256,"height":256,
     "offset":0,"pointer":{"x":"x","y":"y","pressed":"pressed"}},
    {"type":"range","id":"blue","label":"Blue","min":0,"max":255,"step":1},
    {"type":"framebuffer","id":"swatch","label":"Selected color","width":64,"height":24,"offset":"swatch"},
    {"type":"output","index":0,"label":"Packed RGB"}
  ]}
}
```

Compile this module to color-picker.wasm:

```wat
(module
  (memory (export "memory") 5)
  (global (export "swatch") i32 (i32.const 262144))
  (func (export "compute") (param $x i32) (param $y i32)
        (param $pressed i32) (param $blue i32) (param $action i32)
        (result i32)
    (local $i i32) (local $r i32) (local $g i32)
    (local $mask i32) (local $pixel i32)
    (local.set $x (i32.and (local.get $x) (i32.const 255)))
    (local.set $y (i32.and (local.get $y) (i32.const 255)))
    (local.set $blue (i32.and (local.get $blue) (i32.const 255)))
    (local.set $mask (i32.or (i32.const -16777216)
                           (i32.shl (local.get $blue) (i32.const 16))))
    (loop $plane
      (local.set $r (i32.and (local.get $i) (i32.const 255)))
      (local.set $g (i32.shr_u (local.get $i) (i32.const 8)))
      (local.set $pixel (i32.or (local.get $mask)
                         (i32.or (local.get $r)
                            (i32.shl (local.get $g) (i32.const 8)))))
      ;; Draw a crosshair by inverting pixels within three pixels of center.
      (if (i32.or
            (i32.and (i32.eq (local.get $r) (local.get $x))
              (i32.le_u (i32.add (i32.sub (local.get $g) (local.get $y)) (i32.const 3)) (i32.const 6)))
            (i32.and (i32.eq (local.get $g) (local.get $y))
              (i32.le_u (i32.add (i32.sub (local.get $r) (local.get $x)) (i32.const 3)) (i32.const 6))))
        (then (local.set $pixel (i32.xor (local.get $pixel) (i32.const 16777215)))))
      (i32.store (i32.shl (local.get $i) (i32.const 2)) (local.get $pixel))
      (local.set $i (i32.add (local.get $i) (i32.const 1)))
      (br_if $plane (i32.lt_u (local.get $i) (i32.const 65536))))
    ;; Fill the second region with the selected color.
    (local.set $pixel
      (i32.or (local.get $mask)
        (i32.or (local.get $x) (i32.shl (local.get $y) (i32.const 8)))))
    (loop $swatch
      (i32.store (i32.shl (local.get $i) (i32.const 2)) (local.get $pixel))
      (local.set $i (i32.add (local.get $i) (i32.const 1)))
      (br_if $swatch (i32.lt_u (local.get $i) (i32.const 67072))))
    (i32.or (i32.shl (local.get $x) (i32.const 16))
      (i32.or (i32.shl (local.get $y) (i32.const 8)) (local.get $blue)))))
```

The earlier layout format (widgets array, number/range/checkbox/text/output
controls with positional compute inputs, no action number) remains readable
for existing widget definitions.

## Isolation
The widget cannot read or write arbitrary paths, send dialogue messages, send
network requests, use browser storage, execute JS or render arbitrary HTML.
The browser resolves only the definition and the specified WASM within /shared,
and uses a dedicated worker with no imports or network. Framebuffer transfers
carry only validated copies of RGBA8 pixels, not WASM memory or host objects.
Structured view outputs are validated data, and buttons pass numeric actions
to the same WASM only. State changes do not modify definition files or server
state. All displayed strings are text.
