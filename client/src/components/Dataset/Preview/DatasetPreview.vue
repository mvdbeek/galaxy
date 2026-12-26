<script setup lang="ts">
/**
 * Compact preview of a dataset's content, loaded on demand. Datatypes without such a preview, and datasets whose
 * preview can't be loaded, show the peek that was stored with the dataset.
 */
import { computed, ref, watch } from "vue";

import type { HDADetailed } from "@/api";
import type { DatatypeDetails } from "@/api/datatypes";
import type { TabularDataset } from "@/components/Dataset/Tabular/tabularChunk";
import { useConfig } from "@/composables/config";
import { useDatatypeStore } from "@/stores/datatypeStore";
import STATES from "@/utils/datasetStates";

import DatasetImagePreview from "./DatasetImagePreview.vue";
import DatasetTablePreview from "./DatasetTablePreview.vue";
import LoadingSpan from "@/components/LoadingSpan.vue";

/** Mimetypes that every supported browser renders in an <img>. Other image datatypes, e.g. TIFF, need a viewer. */
const BROWSER_IMAGE_MIMETYPES = ["image/bmp", "image/gif", "image/jpeg", "image/png", "image/webp"];
/** Served as plain text, which an <img> rejects, unless the server is configured to trust it. */
const SVG_MIMETYPE = "image/svg+xml";

const props = defineProps<{
    dataset: HDADetailed;
}>();

const datatypeStore = useDatatypeStore();
const { config } = useConfig();

const datatypeDetails = ref<(DatatypeDetails & { mimetype?: string }) | null>(null);
const loadingDatatype = ref(false);
const previewFailed = ref(false);

const previewKey = computed(() => `${props.dataset.id}-${props.dataset.file_ext}`);
const hasContent = computed(() => props.dataset.state === STATES.OK && !props.dataset.purged);

const previewComponent = computed(() => {
    if (!hasContent.value || previewFailed.value || !datatypeDetails.value) {
        return null;
    }
    const mimetype = datatypeDetails.value.mimetype ?? "";
    if (
        BROWSER_IMAGE_MIMETYPES.includes(mimetype) ||
        (mimetype === SVG_MIMETYPE && config.value.serve_xss_vulnerable_mimetypes)
    ) {
        return DatasetImagePreview;
    }
    if (datatypeDetails.value.chunkable && (props.dataset as TabularDataset).metadata_columns) {
        return DatasetTablePreview;
    }
    return null;
});

watch(
    [previewKey, hasContent],
    async (_, __, onCleanup) => {
        let outdated = false;
        onCleanup(() => (outdated = true));

        previewFailed.value = false;
        datatypeDetails.value = null;
        loadingDatatype.value = hasContent.value;
        if (hasContent.value) {
            const details = await datatypeStore.fetchDatatypeDetails(props.dataset.file_ext);
            if (!outdated) {
                datatypeDetails.value = details;
                loadingDatatype.value = false;
            }
        }
    },
    { immediate: true },
);
</script>

<template>
    <LoadingSpan v-if="loadingDatatype" message="Loading preview" />
    <component
        :is="previewComponent"
        v-else-if="previewComponent"
        :key="previewKey"
        :dataset="dataset"
        @error="previewFailed = true" />
    <pre v-else-if="dataset.peek" v-sanitize-html="dataset.peek" class="dataset-peek p-1" />
</template>
