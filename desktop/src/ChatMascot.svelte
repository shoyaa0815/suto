<script lang="ts">
  let pets = $state(0);
  let reacting = $state(false);

  $effect(() => {
    if (!pets) return;
    const timer = setTimeout(() => { reacting = false; }, 750);
    return () => clearTimeout(timer);
  });

  function pet() {
    reacting = true;
    pets += 1;
  }
</script>

<button class="mascot-button" type="button" aria-label="Pet Pip" title="Pet Pip" onclick={pet}>
  {#key pets}
    <span class={['pip', { reacting }]} aria-hidden="true"></span>
    {#if reacting}<span class="heart" aria-hidden="true">♥</span>{/if}
  {/key}
</button>

<style>
  .mascot-button {
    position: relative;
    display: grid;
    place-items: center;
    width: 48px;
    height: 44px;
    padding: 0;
    border-radius: 8px;
    background: transparent;
    flex: none;
  }
  .mascot-button:hover { background: #ffffff0a; }

  .pip {
    position: relative;
    display: block;
    width: 48px;
    height: 40px;
    background: url('./assets/pip-wave.png?no-inline') 0 0 / 400% 100% no-repeat;
    image-rendering: pixelated;
    transform-origin: 50% 82%;
  }
  .pip.reacting { animation: pet 460ms ease-in-out; }

  .heart {
    position: absolute;
    top: 2px;
    right: 1px;
    color: #ff9eaa;
    font-size: 13px;
    line-height: 1;
    animation: float 750ms ease-out both;
  }

  @keyframes pet {
    0%, 100% { transform: none; }
    32% { transform: translateY(2px) rotate(-6deg) scale(1.07, 0.88); }
    64% { transform: translateY(-1px) rotate(4deg); }
  }
  @keyframes float {
    0% { opacity: 0; transform: translateY(5px); }
    25%, 60% { opacity: 1; }
    100% { opacity: 0; transform: translateY(-7px); }
  }

  @media (prefers-reduced-motion: reduce) {
    .pip.reacting, .heart { animation: none; }
  }
</style>
