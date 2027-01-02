<script lang="ts">
  import { clamp, label } from './limits';

  export let start = 0;
  let count = start;

  function add(step: number): void {
    count = clamp(count + step);
  }

  function reset(): void {
    count = start;
  }
</script>

<button on:click={() => add(1)}>{label(count)}</button>
<button on:click={reset}>Reset</button>
