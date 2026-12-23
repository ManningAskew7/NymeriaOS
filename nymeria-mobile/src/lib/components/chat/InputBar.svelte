<script lang="ts">
  import { untrack } from 'svelte';
  import { Button, Icon } from '$lib/components/common';
  import { api } from '$lib/services/api.svelte';
  import { chatStore } from '$lib/stores/chat.svelte';
  import { commandsStore } from '$lib/stores/commands.svelte';
  import { threadsStore } from '$lib/stores/threads.svelte';
  import {
    enterMarker,
    enterSends,
    paletteInsertion,
    paletteQuery,
    paletteRows,
    type PaletteRow,
  } from '$lib/utils/commandSearch';
  import type { AttachmentLimits, FileAttachment } from '$lib/types';
  import FilePreview from './FilePreview.svelte';
  import ImageModal from './ImageModal.svelte';
  import InputHintTips from './InputHintTips.svelte';
  import {
    processFile,
    getFilesFromClipboard,
    getMaxImagesErrorMessage,
    getSupportedFileExtensions,
    DEFAULT_ATTACHMENT_LIMITS,
    type FileProcessingError,
  } from '$lib/utils/fileProcessing';
  import { hapticImpact } from '$lib/utils/haptics';

  interface Props {
    onSend: (message: string, attachments?: FileAttachment[]) => void;
    disabled?: boolean;
    placeholder?: string;
    filesEnabled?: boolean;
    /** Something is typed or attached. */
    composing?: boolean;
  }

  let {
    onSend,
    disabled = false,
    placeholder = 'Message Nymeria…',
    filesEnabled = true,
    composing = $bindable(false),
  }: Props = $props();

  let inputValue = $state('');
  let textareaRef = $state<HTMLTextAreaElement | null>(null);
  let fileInputRef = $state<HTMLInputElement | null>(null);
  let pendingFiles = $state<FileAttachment[]>([]);
  let modalFile = $state<FileAttachment | null>(null);
  let errorMessage = $state<string | null>(null);
  // Escape closes the palette until the "/" name-entry context is left and
  // re-entered. (Resetting the shared catalog instead would re-arm the fetch
  // effect, so the palette reopened on the next tick.)
  let paletteDismissed = $state(false);
  let highlightedCommandIndex = $state(0);
  let paletteRef = $state<HTMLDivElement | null>(null);

  $effect(() => {
    composing = inputValue.trim().length > 0 || pendingFiles.length > 0;
  });

  /** Put the opening of a message in the composer, for the user to finish. */
  export function begin(text: string) {
    inputValue = text;
    // Focused right here, still in the tap that asked for it: a phone opens
    // its keyboard for nothing else.
    textareaRef?.focus();
    requestAnimationFrame(handleInput);
  }

  let isStreaming = $derived(chatStore.isStreaming);
  let isStopping = $derived(chatStore.isStopping);
  let pendingImageCount = $derived(pendingFiles.filter((f) => f.type === 'image').length);
  // After Phase B, non-image attachments are sandboxed at ingress and ride
  // inside the message text (which queues fine). Only image attachments still
  // can't be queued (PendingPrompt schema doesn't carry image_url blocks).
  let canSendWhileStreaming = $derived(inputValue.trim().length > 0 && pendingImageCount === 0);
  let canSend = $derived(
    isStreaming
      ? !disabled && canSendWhileStreaming
      : (inputValue.trim().length > 0 || pendingFiles.length > 0) &&
        !disabled &&
        // The transcript on its way would land over what was sent.
        !chatStore.isLoadingHistory
  );

  // Per-model attachment caps fetched once per thread. Default to the
  // conservative DEFAULT_ATTACHMENT_LIMITS until the backend reply lands.
  let attachmentLimits = $state<AttachmentLimits>(DEFAULT_ATTACHMENT_LIMITS);
  let maxImages = $derived(attachmentLimits.max_images_per_request ?? Infinity);
  let remainingImageSlots = $derived(Math.max(0, maxImages - pendingImageCount));

  $effect(() => {
    const threadId = threadsStore.pageThreadId;
    let cancelled = false;
    api.getAttachmentLimits(threadId).then(
      (response) => {
        if (!cancelled) {
          attachmentLimits = response.limits;
        }
      },
      (error) => {
        console.warn('[InputBar] Failed to fetch attachment limits:', error);
        if (!cancelled) {
          attachmentLimits = DEFAULT_ATTACHMENT_LIMITS;
        }
      }
    );
    return () => {
      cancelled = true;
    };
  });

  // Edit-previous-prompt seeding (backlog #12): entering edit REPLACES the
  // composer content with the edited prompt and its image attachments; leaving
  // edit clears whatever the edit flow left behind. Keyed on the editing id so
  // ordinary typing does not retrigger the seed.
  let _lastEditingId: string | null = null;
  $effect(() => {
    const editingId = chatStore.editingMessageId;
    if (editingId === _lastEditingId) return;
    _lastEditingId = editingId;
    if (editingId !== null) {
      inputValue = chatStore.editingDraft;
      pendingFiles = [...chatStore.editingImageAttachments];
      if (textareaRef) {
        requestAnimationFrame(() => {
          if (textareaRef) {
            textareaRef.style.height = 'auto';
            textareaRef.style.height = Math.min(textareaRef.scrollHeight, 120) + 'px';
            textareaRef.focus();
          }
        });
      }
    } else {
      inputValue = '';
      pendingFiles = [];
      if (textareaRef) {
        textareaRef.style.height = 'auto';
      }
    }
  });

  // Composer restore (backlog #16): a stopped turn hands queued prompts
  // back; append them below whatever is already drafted, separated by ---.
  // The draft read is untracked so the effect only re-runs on the channel,
  // not on every keystroke.
  $effect(() => {
    const restored = chatStore.composerRestore;
    if (!restored) return;
    chatStore.consumeComposerRestore();
    untrack(() => {
      inputValue = inputValue.trim() ? `${inputValue}\n---\n${restored}` : restored;
    });
    if (textareaRef) {
      requestAnimationFrame(() => {
        if (textareaRef) {
          textareaRef.style.height = 'auto';
          textareaRef.style.height = Math.min(textareaRef.scrollHeight, 120) + 'px';
          textareaRef.focus();
        }
      });
    }
  });

  // The palette model (matching, ranking, insertion, markers) lives in the
  // shared commandSearch util; the catalog comes from the shared commands
  // store, which also feeds the send-path routing in ChatPanel. The query
  // survives spaces while the text can still be a command (`/thread sw`). No
  // row cap: the palette scrolls (max-height + scroll-into-view below).
  let slashQuery = $derived(paletteQuery(inputValue));
  let filteredRows = $derived(
    slashQuery === null ? [] : paletteRows(commandsStore.commands, slashQuery)
  );
  let showCommandPalette = $derived(
    slashQuery !== null &&
    !paletteDismissed &&
    filteredRows.length > 0 &&
    !disabled &&
    !isStreaming
  );

  $effect(() => {
    if (slashQuery !== null) {
      void commandsStore.ensureLoaded();
    }
  });

  $effect(() => {
    if (slashQuery === null) {
      paletteDismissed = false;
    }
  });

  // New rows, new choice: the highlight goes back to the most relevant row
  // instead of keeping a position in a list that just changed under it.
  $effect(() => {
    void filteredRows;
    highlightedCommandIndex = 0;
  });

  $effect(() => {
    void highlightedCommandIndex;
    void filteredRows;
    if (!paletteRef) return;
    const active = paletteRef.children[highlightedCommandIndex] as HTMLElement | undefined;
    active?.scrollIntoView({ block: 'nearest' });
  });

  function insertCommand(row: PaletteRow) {
    hapticImpact('light');
    inputValue = paletteInsertion(row);
    requestAnimationFrame(() => {
      if (!textareaRef) return;
      textareaRef.style.height = 'auto';
      textareaRef.style.height = Math.min(textareaRef.scrollHeight, 120) + 'px';
      textareaRef.focus();
    });
  }

  function handleSubmit() {
    if (!canSend) return;
    hapticImpact('light');
    const wasEditing = chatStore.isEditing;
    onSend(inputValue.trim(), pendingFiles.length > 0 ? pendingFiles : undefined);
    if (wasEditing) {
      // Keep the draft: a successful edit-send exits edit mode, which clears
      // the composer via the $effect above; a refused one (rewind failed,
      // thread became busy) keeps edit mode so nothing typed is lost.
      return;
    }
    inputValue = '';
    pendingFiles = [];
    if (textareaRef) {
      textareaRef.style.height = 'auto';
    }
  }

  function handleSendClick() {
    handleSubmit();
  }

  function handleStopClick() {
    chatStore.stopGenerating(threadsStore.currentThreadId ?? undefined);
  }

  function handleKeyDown(event: KeyboardEvent) {
    if (showCommandPalette) {
      if (event.key === 'ArrowDown') {
        event.preventDefault();
        highlightedCommandIndex = (highlightedCommandIndex + 1) % filteredRows.length;
        return;
      }
      if (event.key === 'ArrowUp') {
        event.preventDefault();
        highlightedCommandIndex =
          (highlightedCommandIndex - 1 + filteredRows.length) % filteredRows.length;
        return;
      }
      // Tab and plain Enter take the highlighted row, except that Enter on a
      // row the text already spells sends what was typed (Enter is send
      // here), so it never swaps a complete command for a row nobody picked
      // (enterSends). Shift+Enter stays a newline.
      const row = filteredRows[highlightedCommandIndex];
      const plainEnter =
        event.key === 'Enter' && !event.shiftKey && !event.ctrlKey && !event.metaKey && !event.altKey;
      if (event.key === 'Tab' || (plainEnter && !enterSends(row, inputValue))) {
        event.preventDefault();
        insertCommand(row);
        return;
      }
      if (event.key === 'Escape') {
        paletteDismissed = true;
        return;
      }
    }

    // Mobile: Enter sends, Shift+Enter for newline
    if (event.key === 'Enter' && !event.shiftKey) {
      event.preventDefault();
      handleSubmit();
    }
  }

  function handleInput() {
    if (textareaRef) {
      textareaRef.style.height = 'auto';
      textareaRef.style.height = Math.min(textareaRef.scrollHeight, 120) + 'px';
    }
  }

  function showError(message: string) {
    errorMessage = message;
    setTimeout(() => {
      errorMessage = null;
    }, 4000);
  }

  async function addFiles(files: File[]) {
    let imagesRemaining = remainingImageSlots;
    let droppedImages = 0;
    for (const file of files) {
      try {
        const attachment = await processFile(file);
        if (attachment.type === 'image') {
          if (imagesRemaining <= 0) {
            droppedImages += 1;
            continue;
          }
          imagesRemaining -= 1;
        }
        pendingFiles = [...pendingFiles, attachment];
      } catch (error) {
        const processingError = error as FileProcessingError;
        showError(processingError.message);
      }
    }
    if (droppedImages > 0) {
      showError(getMaxImagesErrorMessage(maxImages));
    }
  }

  function removeFile(id: string) {
    pendingFiles = pendingFiles.filter((f) => f.id !== id);
  }

  function openFileModal(file: FileAttachment) {
    if (file.type === 'image') {
      modalFile = file;
    }
  }

  function closeModal() {
    modalFile = null;
  }

  async function handlePaste(event: ClipboardEvent) {
    if (!filesEnabled || !event.clipboardData) return;
    const pastedFiles = getFilesFromClipboard(event.clipboardData);
    if (pastedFiles.length > 0) {
      event.preventDefault();
      await addFiles(pastedFiles);
    }
  }

  async function handleFileSelect(event: Event) {
    const input = event.target as HTMLInputElement;
    if (!input.files) return;
    const files = Array.from(input.files);
    await addFiles(files);
    input.value = '';
  }

  function openFilePicker() {
    fileInputRef?.click();
  }

  async function openCamera() {
    try {
      const { Camera, CameraResultType, CameraSource } = await import('@capacitor/camera');
      const photo = await Camera.getPhoto({
        quality: 85,
        allowEditing: false,
        resultType: CameraResultType.DataUrl,
        source: CameraSource.Camera,
      });

      if (photo.dataUrl) {
        const attachment: FileAttachment = {
          id: `photo-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
          type: 'image',
          dataUrl: photo.dataUrl,
          mimeType: `image/${photo.format || 'jpeg'}`,
          name: `photo_${new Date().toISOString().slice(0, 19).replace(/[:T]/g, '-')}.${photo.format || 'jpg'}`,
          size: Math.round((photo.dataUrl.length * 3) / 4),
        };
        pendingFiles = [...pendingFiles, attachment];
      }
    } catch (error) {
      if (error instanceof Error && error.message.includes('User cancelled')) {
        // User cancelled camera — not an error
      } else {
        console.warn('[InputBar] Camera not available:', error);
        showError('Camera not available. Use the attach button instead.');
      }
    }
  }
</script>

<div class="input-container">
  {#if chatStore.isEditing}
    <div class="editing-banner">
      <Icon name="edit" size={14} />
      <span>Editing your message. Sending rewinds the conversation to this point.</span>
      <button
        type="button"
        class="editing-cancel"
        onclick={() => chatStore.cancelEdit()}
        aria-label="Cancel editing"
      >
        <Icon name="x" size={16} />
      </button>
    </div>
  {/if}

  {#if errorMessage}
    <div class="error-banner">
      <Icon name="error" size={14} />
      <span>{errorMessage}</span>
    </div>
  {/if}

  <FilePreview files={pendingFiles} onRemove={removeFile} onFileClick={openFileModal} />

  {#if showCommandPalette}
    <div class="command-palette" bind:this={paletteRef}>
      {#each filteredRows as row, index (row.key)}
        {@const marker = enterMarker(row.command)}
        <button
          type="button"
          class="command-option"
          class:active={index === highlightedCommandIndex}
          onmousedown={(event) => event.preventDefault()}
          onclick={() => insertCommand(row)}
        >
          <span class="command-name">/{row.spelling}</span>
          <span class="command-description"
            >{#if row.kind === 'alias'}<span class="command-target">→ /{row.command.name}</span
              >{/if}{row.description}</span
          >
          {#if marker}
            <span class="command-marker" class:changes-state={marker.changesState}
              >{marker.label}</span
            >
          {/if}
          <code class="command-usage">{row.usage}</code>
        </button>
      {/each}
    </div>
  {/if}

  <!-- "/" discoverability + feature tips (backlog #135): above the composer,
       where the soft keyboard cannot cover it while the keyboard-height
       wiring is dead (backlog #145). -->
  <InputHintTips paused={inputValue.trim().length > 0} />

  <div class="input-bar">
    {#if filesEnabled}
      <input
        bind:this={fileInputRef}
        type="file"
        accept={getSupportedFileExtensions()}
        multiple
        class="file-input-hidden"
        onchange={handleFileSelect}
      />
      <button
        class="attach-btn"
        onclick={openFilePicker}
        disabled={disabled || isStreaming}
        aria-label="Attach files"
      >
        <Icon name="paperclip" size={22} />
      </button>
      <button
        class="attach-btn"
        onclick={openCamera}
        disabled={disabled || isStreaming}
        aria-label="Take photo"
      >
        <Icon name="camera" size={22} />
      </button>
    {/if}

    <textarea
      bind:this={textareaRef}
      bind:value={inputValue}
      onkeydown={handleKeyDown}
      oninput={handleInput}
      onpaste={handlePaste}
      {placeholder}
      {disabled}
      rows="1"
      class="message-input"
    ></textarea>

    {#if isStreaming}
      <button
        class="send-btn streaming"
        class:stopping={isStopping}
        onclick={handleStopClick}
        disabled={isStopping}
        aria-label={isStopping ? 'Stopping' : 'Stop response'}
      >
        <Icon name="stop" size={16} />
      </button>
    {/if}
    <button
      class="send-btn"
      onclick={handleSendClick}
      disabled={!canSend}
      aria-label={isStreaming ? 'Queue message' : 'Send message'}
    >
      <Icon name="send" size={20} />
    </button>
  </div>
</div>

<ImageModal image={modalFile} onClose={closeModal} />

<style>
  .input-container {
    position: relative;
    border-top: 1px solid var(--border-subtle);
    background: var(--bg-elevated);
    padding: var(--spacing-sm) var(--spacing-md);
    padding-bottom: calc(var(--spacing-sm) + var(--keyboard-height, 0px));
    transition: padding-bottom var(--transition-fast);
    flex-shrink: 0;
  }

  .input-bar {
    display: flex;
    align-items: flex-end;
    gap: var(--spacing-sm);
  }

  .command-palette {
    position: absolute;
    left: var(--spacing-sm);
    right: var(--spacing-sm);
    bottom: calc(100% + var(--spacing-xs));
    z-index: 20;
    max-height: 260px;
    overflow-y: auto;
    padding: var(--spacing-xs);
    border: 1px solid var(--border-subtle);
    border-radius: var(--radius-md);
    background: var(--bg-elevated);
    box-shadow: var(--shadow-lg);
  }

  .command-option {
    display: grid;
    grid-template-columns: 92px 1fr auto;
    gap: 2px var(--spacing-sm);
    width: 100%;
    min-height: 48px;
    padding: var(--spacing-sm);
    border: none;
    border-radius: var(--radius-sm);
    background: transparent;
    color: var(--text-primary);
    text-align: left;
  }

  .command-option:hover,
  .command-option.active {
    background: color-mix(in srgb, var(--accent-primary) 12%, transparent);
  }

  .command-name {
    font-family: var(--font-mono);
    font-size: var(--font-size-sm);
    color: var(--accent-primary);
  }

  .command-description {
    min-width: 0;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
    font-size: var(--font-size-sm);
    color: var(--text-secondary);
  }

  /* An alias row names the command it runs ahead of its description. */
  .command-target {
    margin-right: var(--spacing-xs);
    font-family: var(--font-mono);
    color: var(--text-muted);
  }

  .command-usage {
    grid-column: 1 / -1;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
    font-family: var(--font-mono);
    font-size: var(--font-size-xs);
    color: var(--text-muted);
  }

  /* What Enter does, at the end of the row's first line. Read-only markers
     are plain muted words; a marker for a command that changes state at once
     is outlined amber and heavier, so it reads apart by shape and weight, not
     by hue alone. Amber text holds 4.5:1 on the palette and on the
     highlighted row in every theme (worst: Light, highlighted, 5.0:1). */
  .command-marker {
    align-self: start;
    min-width: 6ch;
    padding: 0 var(--spacing-xs);
    border: 1px solid transparent;
    border-radius: var(--radius-sm);
    font-size: var(--font-size-xs);
    font-weight: 500;
    line-height: 1.5;
    text-align: center;
    color: var(--text-muted);
  }

  .command-marker.changes-state {
    border-color: color-mix(in srgb, var(--warning) 50%, transparent);
    font-weight: 600;
    color: var(--warning);
  }

  .attach-btn {
    display: flex;
    align-items: center;
    justify-content: center;
    width: var(--touch-target-min);
    height: var(--touch-target-min);
    border-radius: var(--radius-md);
    color: var(--text-secondary);
    flex-shrink: 0;
    background: none;
    border: none;
  }

  .attach-btn:active:not(:disabled) {
    background: var(--bg-hover);
    color: var(--accent-primary);
  }

  .attach-btn:disabled {
    opacity: 0.4;
  }

  .message-input {
    flex: 1;
    min-height: var(--touch-target-min);
    max-height: 120px;
    padding: 10px var(--spacing-md);
    background: var(--bg-elevated-2);
    border: 1px solid var(--border-subtle);
    border-radius: var(--radius-lg);
    color: var(--text-primary);
    font-family: inherit;
    font-size: 16px; /* Prevents iOS zoom */
    line-height: 1.4;
    resize: none;
    overflow-y: auto;
    transition: border-color var(--transition-fast);
  }

  .message-input:focus {
    outline: none;
    border-color: var(--accent-primary);
    box-shadow: none;
  }

  .message-input::placeholder {
    color: var(--text-muted);
  }

  .message-input:disabled {
    opacity: 0.5;
  }

  .send-btn {
    display: flex;
    align-items: center;
    justify-content: center;
    width: var(--touch-target-min);
    height: var(--touch-target-min);
    border-radius: 50%;
    background: var(--accent-primary);
    color: var(--bg-base);
    flex-shrink: 0;
    border: none;
    transition: all var(--transition-fast);
  }

  .send-btn.streaming {
    background: var(--error);
    color: white;
  }

  /* Stop-in-flight state (backlog #11): pulse until the backend confirms
     the abort; the global reduced-motion floor disables the animation. */
  .send-btn.streaming.stopping:disabled {
    opacity: 1;
    animation: pulse 1.2s var(--ease-out) infinite;
  }

  .send-btn:disabled {
    opacity: 0.3;
  }

  .send-btn:active:not(:disabled) {
    transform: scale(0.95);
  }

  .file-input-hidden {
    position: absolute;
    width: 0;
    height: 0;
    opacity: 0;
    pointer-events: none;
  }

  .error-banner {
    display: flex;
    align-items: center;
    gap: var(--spacing-xs);
    padding: var(--spacing-xs) var(--spacing-sm);
    margin-bottom: var(--spacing-xs);
    background: rgba(var(--error-rgb), 0.1);
    color: var(--error);
    font-size: var(--font-size-sm);
    border-radius: var(--radius-md);
  }

  .editing-banner {
    display: flex;
    align-items: center;
    gap: var(--spacing-xs);
    padding: var(--spacing-xs) var(--spacing-xs) var(--spacing-xs) var(--spacing-sm);
    margin-bottom: var(--spacing-xs);
    background: color-mix(in srgb, var(--accent-primary) 10%, transparent);
    color: var(--text-secondary);
    font-size: var(--font-size-sm);
    border-radius: var(--radius-md);
  }

  .editing-banner span {
    flex: 1;
    min-width: 0;
  }

  .editing-cancel {
    display: flex;
    align-items: center;
    justify-content: center;
    width: var(--touch-target-min);
    height: var(--touch-target-min);
    border-radius: var(--radius-md);
    background: transparent;
    color: var(--text-muted);
    border: none;
    flex-shrink: 0;
  }

  .editing-cancel:active {
    color: var(--text-primary);
    background: var(--bg-hover);
  }
</style>
