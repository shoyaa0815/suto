<script lang="ts">
  let greeting = $state(0);
</script>

<section class="home" aria-label="Home">
  <div class="mascot-display">
    {#key greeting}
      <div class="mascot" role="img" aria-label="Pixel-art Pip, a red virus-inspired mascot waving hello"></div>
    {/key}
    <button class="wave-button" onclick={() => (greeting += 1)}>Wave to Pip</button>
  </div>
</section>

<style>
  .home {
    display: grid;
    align-content: center;
    padding: 24px;
    min-height: calc(100dvh - 152px);
    border: 1px solid #42252c;
    border-radius: 22px;
    background: radial-gradient(ellipse at 50% 44%, #4b232b, #23191d 67%, #21191c);
  }

  .wave-button {
    min-height: 48px;
    border-radius: 28px;
    padding: 10px 20px;
    color: #f8c8c9;
    border: 1px solid #895359;
    background: #312025;
  }
  .wave-button:hover { background: #502d36; }
  .mascot-display { display: grid; justify-items: center; gap: 16px; }

  .mascot {
    width: min(480px, 100%, max(240px, calc(120dvh - 310px)));
    aspect-ratio: 48 / 40;
    background: url('./assets/pip-wave.png?no-inline') 0 0 / 400% 100% no-repeat;
    image-rendering: pixelated;
    animation: wave 1.35s step-end both;
  }

  @keyframes wave {
    0%, 100% { background-position-x: 0%; }
    12%, 48%, 72% { background-position-x: calc(100% / 3); }
    24%, 40%, 60%, 88% { background-position-x: calc(200% / 3); }
    32%, 80% { background-position-x: 100%; }
  }

  @media (prefers-reduced-motion: reduce) { .mascot { animation: none; } }

  @media (max-width: 680px) {
    .home { min-height: calc(100dvh - 190px); padding-inline: 12px; }
  }
</style>
