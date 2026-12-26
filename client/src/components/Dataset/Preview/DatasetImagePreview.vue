<script setup lang="ts">
import { computed, ref } from "vue";

import type { HDADetailed } from "@/api";
import { withPrefix } from "@/utils/redirect";
import { bytesToString } from "@/utils/utils";

import GButton from "@/components/BaseComponents/GButton.vue";

/** The browser gets the original image, so larger ones are only loaded when asked for. */
const MAX_AUTOLOAD_BYTES = 10 * 1024 * 1024;
/** A small file can still decode to a huge bitmap: this many pixels take 200 MB of memory. */
const MAX_AUTOLOAD_PIXELS = 50_000_000;

interface ImageDataset extends HDADetailed {
    metadata_width?: number | string | null;
    metadata_height?: number | string | null;
}

const props = defineProps<{
    dataset: ImageDataset;
}>();

const emit = defineEmits<{
    (e: "error"): void;
}>();

const requested = ref(false);

const isLarge = computed(() => {
    const pixels = Number(props.dataset.metadata_width ?? 0) * Number(props.dataset.metadata_height ?? 0);
    return props.dataset.file_size > MAX_AUTOLOAD_BYTES || pixels > MAX_AUTOLOAD_PIXELS;
});

const imageUrl = computed(() => withPrefix(`/api/datasets/${props.dataset.id}/display`));
</script>

<template>
    <div class="dataset-image-preview">
        <GButton v-if="isLarge && !requested" size="small" @click="requested = true">
            Load image preview ({{ bytesToString(dataset.file_size) }})
        </GButton>
        <!-- not draggable by itself, so that dragging it drags the history item -->
        <img
            v-else
            :src="imageUrl"
            :alt="`Preview of ${dataset.name}`"
            loading="lazy"
            draggable="false"
            @error="emit('error')" />
    </div>
</template>

<style scoped lang="scss">
.dataset-image-preview {
    margin-top: 5px;

    img {
        display: block;
        max-width: 100%;
        max-height: 15rem;
        border-radius: 3px;
        // transparent images are mostly drawn for a white page
        background: white;
    }
}
</style>
