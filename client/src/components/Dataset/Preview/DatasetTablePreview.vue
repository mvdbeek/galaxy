<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from "vue";

import { GalaxyApi } from "@/api";
import {
    fitRow,
    getColumnHeaders,
    getDelimiter,
    parseChunkData,
    type TabularChunk,
    type TabularDataset,
} from "@/components/Dataset/Tabular/tabularChunk";

import LoadingSpan from "@/components/LoadingSpan.vue";

const PREVIEW_BYTES = 16 * 1024;
const MAX_ROWS = 5;
const MAX_COLUMNS = 50;
const MAX_CELL_LENGTH = 256;

const props = defineProps<{
    dataset: TabularDataset;
}>();

const emit = defineEmits<{
    (e: "error"): void;
}>();

const chunk = ref<TabularChunk | null>(null);
const abortController = new AbortController();

const columnCount = computed(() => props.dataset.metadata_columns ?? 0);

const headers = computed(() =>
    getColumnHeaders(Math.min(columnCount.value, MAX_COLUMNS), chunk.value?.column_names ?? []),
);

const rows = computed(() => {
    if (!chunk.value) {
        return [];
    }
    return parseChunkData(chunk.value.ck_data, getDelimiter(props.dataset))
        .slice(chunk.value.data_line_offset)
        .filter((row) => row.some((cell) => cell !== ""))
        .slice(0, MAX_ROWS)
        .map((row) => fitRow(row, columnCount.value).slice(0, MAX_COLUMNS).map(shorten));
});

function shorten(cell: string) {
    return cell.length > MAX_CELL_LENGTH ? `${cell.slice(0, MAX_CELL_LENGTH)}…` : cell;
}

async function loadChunk() {
    try {
        const { data, error } = await GalaxyApi().GET("/api/datasets/{history_content_id}/display", {
            params: {
                path: { history_content_id: props.dataset.id },
                query: { preview: true, offset: 0, ck_size: PREVIEW_BYTES },
            },
            signal: abortController.signal,
        });
        if (error) {
            throw error;
        }
        chunk.value = data as unknown as TabularChunk;
        if (rows.value.length === 0) {
            emit("error");
        }
    } catch (e) {
        if (!abortController.signal.aborted) {
            console.debug(`Could not load the preview of dataset ${props.dataset.id}`, e);
            emit("error");
        }
    }
}

onMounted(loadChunk);
onBeforeUnmount(() => abortController.abort());
</script>

<template>
    <LoadingSpan v-if="!chunk" message="Loading preview" />
    <div v-else class="dataset-peek p-1">
        <table cellspacing="0" cellpadding="3">
            <thead>
                <!-- same markup as column_index_header_cell() in lib/galaxy/datatypes/tabular.py -->
                <tr>
                    <th v-for="header in headers" :key="header.key" class="column-index-header" :title="header.title">
                        <span class="column-index">
                            <span class="column-number">{{ header.number }}</span>
                            <span v-if="header.name" class="column-name">{{ header.name }}</span>
                        </span>
                    </th>
                </tr>
            </thead>
            <tbody>
                <tr v-for="(row, rowIndex) in rows" :key="rowIndex">
                    <!-- a single cell is a line that isn't split into columns, e.g. a comment -->
                    <td v-for="(cell, index) in row" :key="index" :colspan="row.length === 1 ? headers.length : 1">
                        {{ cell }}
                    </td>
                </tr>
            </tbody>
        </table>
    </div>
</template>

<style scoped lang="scss">
td {
    white-space: pre;
}
</style>
