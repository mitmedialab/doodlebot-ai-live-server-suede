<script lang="ts" module>
  import type { DrawingProgress } from "./api";
  import { inkForHex } from "./color";

  type Point = [number, number];

  const lengthOf = (points: Point[]) =>
    points
      .slice(1)
      .reduce(
        (sum, [x, y], i) => sum + Math.hypot(x - points[i][0], y - points[i][1]),
        0,
      );

  /** A drawing the robot is part-way through: every command's ink, and how many
   *  of those commands are finished. */
  export class LiveDrawingModel {
    readonly segments: { points: string; length: number }[];
    readonly viewBox: string;
    /** Pen width, in the drawing's own millimetres. */
    readonly strokeWidth: number;
    readonly color: string;
    /** Commands finished; the robot is working on the one at this index. */
    completed = $state(0);

    private readonly totalLength: number;

    readonly done = $derived.by(() => this.completed >= this.segments.length);
    /** Share of the ink laid down by finished commands, 0 to 100. */
    readonly percent = $derived.by(() => {
      if (this.done) return 100;
      const drawn = this.segments
        .slice(0, this.completed)
        .reduce((sum, s) => sum + s.length, 0);
      return Math.floor((100 * drawn) / (this.totalLength || 1));
    });

    constructor(segments: Point[][], color: string, completed: number) {
      this.segments = segments.map((points) => ({
        points: points.map((p) => p.join(",")).join(" "),
        length: lengthOf(points),
      }));
      this.totalLength = this.segments.reduce((sum, s) => sum + s.length, 0);
      this.color = inkForHex(color);
      this.completed = completed;

      const all = segments.flat();
      const xs = all.map((p) => p[0]);
      const ys = all.map((p) => p[1]);
      const x = Math.min(...xs);
      const y = Math.min(...ys);
      const width = Math.max(...xs) - x;
      const height = Math.max(...ys) - y;
      this.strokeWidth = Math.max(width, height, 1) / 60;
      const pad = 1.5 * this.strokeWidth; // room for the thicker highlight
      this.viewBox = `${x - pad} ${y - pad} ${width + 2 * pad} ${height + 2 * pad}`;
    }
  }

  /** Apply one progress message. The first message for a drawing carries its
   *  geometry; without that there is nothing to show yet, so it's ignored. */
  export function updateLiveDrawing(
    current: LiveDrawingModel | undefined,
    { segments, color, completed }: DrawingProgress,
  ): LiveDrawingModel | undefined {
    if (current) {
      current.completed = Math.max(current.completed, completed);
      return current;
    }
    if (!segments?.some((points) => points.length > 1)) return undefined;
    return new LiveDrawingModel(segments, color, completed);
  }
</script>

<script lang="ts">
  let { model }: { model: LiveDrawingModel } = $props();
</script>

<svg
  viewBox={model.viewBox}
  role="img"
  aria-label={model.done
    ? "Your finished drawing"
    : `Your drawing, ${model.percent}% drawn`}
  style:--pen={model.color}
  style:--width={`${model.strokeWidth}px`}
>
  {#each model.segments as { points, length }, i (i)}
    {#if length > 0}
      <polyline class="todo" {points} />
    {/if}
  {/each}
  <!-- finished segments, plus the whole of the one being drawn, highlighted -->
  {#each model.segments.slice(0, model.completed + 1) as { points, length }, i (i)}
    {#if length > 0}
      <polyline class="ink" class:drawing={i === model.completed} {points} />
    {/if}
  {/each}
</svg>

<style>
  svg {
    display: block;
    width: 100%;
    height: 100%;
  }
  polyline {
    fill: none;
    stroke-width: var(--width);
    stroke-linecap: round;
    stroke-linejoin: round;
  }
  .todo {
    stroke: #dfe2ea;
  }
  .ink {
    stroke: var(--pen);
  }
  /* thicker and gently pulsing, to stand out from the finished ink */
  .drawing {
    stroke-width: calc(2.5 * var(--width));
    animation: pulse 1.2s ease-in-out infinite alternate;
  }
  @keyframes pulse {
    to {
      opacity: 0.45;
    }
  }
  @media (prefers-reduced-motion: reduce) {
    .drawing {
      animation: none;
    }
  }
</style>
