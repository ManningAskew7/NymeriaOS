<script lang="ts">
  import { modelsStore } from '$lib/stores/models.svelte';
  import type { ModelMetadata } from '$lib/types';

  /** One-line facts about the selected model: context, pricing, capabilities. */
  interface Props {
    meta: ModelMetadata;
  }

  let { meta }: Props = $props();
</script>

<div class="model-meta-hint">
  <span class="meta-name">{meta.name}</span>
  <span class="meta-details">
    {modelsStore.formatContext(meta.context_length)} ctx
    {#if meta.pricing_prompt != null}&middot; In: {modelsStore.formatPrice(meta.pricing_prompt)}{/if}
    {#if meta.pricing_completion != null}&middot; Out: {modelsStore.formatPrice(meta.pricing_completion)}{/if}
    {#if meta.input_modalities.includes('image')}&middot; Vision{/if}
    {#if meta.supported_parameters.includes('reasoning')}&middot; Reasoning{/if}
  </span>
</div>

<style>
  .model-meta-hint {
    display: flex;
    flex-wrap: wrap;
    align-items: baseline;
    gap: var(--spacing-xs);
    padding: 6px 10px;
    background: var(--glass-bg);
    border: 1px solid var(--glass-border);
    border-radius: var(--radius-sm);
    font-size: var(--font-size-xs);
  }

  .meta-name {
    color: var(--text-primary);
    font-weight: 500;
  }

  .meta-details {
    color: var(--text-muted);
  }
</style>
