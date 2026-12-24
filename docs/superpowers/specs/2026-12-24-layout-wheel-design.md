# Layout wheel

Status: approved on 2026-12-24.

## Intent

Six of the seven slices of the dashboard wheel are layouts. One Layout slot replaces them, so the main wheel has space for other functions later.

## Design

- **Main wheel:** five equal slots. Settings is at the bottom center. Layout is at 36°, near 1 o'clock. The three other slots are free: they show an outline and do nothing.
- **Layout wheel:** when the finger stays on Layout for the hold time (`menuHoldMs`), the six layouts replace the main slots. The center does not move. Clockwise from 1 o'clock: Rail, Dashboard, Month, Photo, Glance, Bar.
- **Preview:** the screen shows the layout that the finger points to.
- **Lift:** on a layout, the frame keeps it. In the middle, nothing changes. The wheel closes in all cases.

## Rules

- When the layout wheel opens, no layout is selected until the finger moves 24 px.
- A lift on Layout before the hold time closes the wheel and changes nothing.
- There is no action to go back from the layout wheel to the main wheel.

## Approaches

| Approach | Result |
|---|---|
| Replace the slots in the same place | Selected. The wheel does not move and keeps its size. |
| Center the layout wheel on the finger | Rejected. The wheel jumps and can go off the screen near an edge. |
| Show the layouts in a second outer ring | Rejected. The wheel covers more of the preview. |

## Not included

- Functions for the free slots.
- A new setting. The current hold time applies to the two wheels.
