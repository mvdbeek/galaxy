<script setup lang="ts">
import { useInfiniteScroll } from "@vueuse/core";
import axios from "axios";
import { computed, reactive, ref } from "vue";

import type { TableField } from "@/components/Common/GTable.types";
import { getAppRoot } from "@/onload/loadConfig";
import { errorMessageAsString } from "@/utils/simple-error";

import {
    fitRow,
    getColumnHeaders,
    getDelimiter,
    parseChunkData,
    type TabularChunk,
    type TabularDataset,
} from "./tabularChunk";

import GAlert from "@/components/BaseComponents/GAlert.vue";
import GTable from "@/components/Common/GTable.vue";

interface TabularChunkedViewProps {
    options: TabularDataset;
}

const props = defineProps<TabularChunkedViewProps>();

const offset = ref(0);
const atEOF = ref(false);
const errorMessage = ref("");

// The page layout scrolls in an inner container, not the window, so the
// component owns its scroll container. Chunks load while the container is
// within 100px of its bottom or not yet filled.
const scrollContainer = ref<HTMLElement | null>(null);
const { isLoading } = useInfiniteScroll(scrollContainer, nextChunk, {
    distance: 100,
    canLoadMore: () => !atEOF.value && !errorMessage.value,
});

const tabularData = reactive<{ rows: string[][] }>({
    rows: [],
});

// Column names from the server, the same ones the dataset peek shows. Every chunk carries them.
const chunkColumnNames = ref<(string | null)[]>();

const columns = computed(() => {
    const columns = Array(props.options.metadata_columns);
    const columnNames = chunkColumnNames.value ?? props.options.metadata_column_names ?? [];
    columnNames.forEach((columnName, index) => {
        columns[index] = columnName ?? undefined;
    });
    return columns;
});

const columnStyle = computed(() => {
    const columnStyle = Array(props.options.metadata_columns);
    if (props.options.metadata_column_types && props.options.metadata_column_types?.length > 0) {
        props.options.metadata_column_types.forEach((column_type, index) => {
            columnStyle[index] = column_type === "str" || column_type === "list" ? "text-left" : "text-right";
        });
    }
    return columnStyle;
});

const headers = computed(() => getColumnHeaders(columns.value.length, columns.value));

function headSlot(key: string) {
    return `head(${key})`;
}

const fields = computed<TableField[]>(() => {
    return headers.value.map((header, index) => ({
        key: header.key,
        // plain-text label; the head slot in the template renders the number and the name
        label: header.label,
        headerClass: "column-index-header",
        cellClass: columnStyle.value[index],
    }));
});

const tableRows = computed(() => {
    return tabularData.rows.map((row) => {
        const paddedRow =
            row.length < columns.value.length ? row.concat(Array(columns.value.length - row.length).fill("")) : row;

        return Object.fromEntries(headers.value.map(({ key }, index) => [key, paddedRow[index] ?? ""]));
    });
});

const chunkUrl = computed(() => {
    return `${getAppRoot()}dataset/display?dataset_id=${props.options.id}`;
});

function processChunk(chunk: TabularChunk) {
    if (chunk.column_names) {
        chunkColumnNames.value = chunk.column_names;
    }
    const parsedChunk = parseChunkData(chunk.ck_data, getDelimiter(props.options));
    const skippedLines = offset.value === 0 ? chunk.data_line_offset || 0 : 0;
    parsedChunk.forEach((row: string[], index: number) => {
        if (index >= skippedLines) {
            // TODO test perf of a batch update instead of individual row pushes?
            tabularData.rows.push(fitRow(row, columns.value.length));
        }
    });
    // update new offset
    offset.value = chunk.offset;
}

async function nextChunk() {
    // Attempt to fetch next chunk, given the current offset.
    try {
        const response = await axios.get(chunkUrl.value, {
            params: {
                offset: offset.value,
            },
        });
        if (response.data.ck_data === "") {
            // Galaxy returns an empty chunk if there's no more.
            atEOF.value = true;
        } else {
            // Otherwise process the chunk.
            processChunk(response.data);
        }
    } catch (error) {
        errorMessage.value = errorMessageAsString(error);
    }
}
</script>

<template>
    <div ref="scrollContainer" class="h-100 overflow-auto">
        <!-- TODO loading spinner locked to top right -->
        <GTable compact hover striped :fields="fields" :items="tableRows" :load-more-loading="isLoading">
            <!-- same markup as column_index_header_cell() in lib/galaxy/datatypes/tabular.py -->
            <template v-for="header in headers" :key="header.key" v-slot:[headSlot(header.key)]>
                <span class="column-index" :title="header.title">
                    <span class="column-number">{{ header.number }}</span>
                    <span v-if="header.name" class="column-name">{{ header.name }}</span>
                </span>
            </template>
        </GTable>
        <GAlert v-if="errorMessage" variant="danger" show>
            {{ errorMessage }}
        </GAlert>
    </div>
</template>

<style scoped lang="scss">
@import "@/style/scss/theme/blue.scss";
@import "@/style/scss/_column-index.scss";

:deep(.g-table thead th.column-index-header) {
    @include column-index-header;
    padding: 0.25rem 0.75rem;
    font-size: 0.85em;
}
:deep(.g-table tbody td) {
    @include column-index-data-cell;
}
</style>
