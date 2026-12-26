import { parse } from "csv-parse/sync";

import type { HDADetailed } from "@/api";

/** Part of a tabular dataset, as returned by the dataset display endpoint when it is given an offset. */
export interface TabularChunk {
    ck_data: string;
    offset: number;
    data_line_offset: number;
    column_names?: (string | null)[];
}

export interface TabularDataset extends HDADetailed {
    metadata_columns?: number;
    metadata_column_types?: string[];
    metadata_column_names?: string[];
}

export function getDelimiter(dataset: TabularDataset) {
    return dataset.file_ext === "csv" ? "," : "\t";
}

/** Number, name and title of each column, for the column index above the rows. */
export function getColumnHeaders(columnCount: number, columnNames: (string | null | undefined)[]) {
    return Array.from({ length: columnCount }, (_, index) => {
        const name = columnNames[index] || undefined;
        const label = name ? `Column ${index + 1}: ${name}` : `Column ${index + 1}`;
        return {
            key: `column_${index}`,
            number: index + 1,
            name,
            label,
            title: `${label}. Galaxy metadata, not part of the file.`,
        };
    });
}

export function parseChunkData(chunkData: string, delimiter: string): string[][] {
    try {
        return parse(chunkData, { delimiter, relax_quotes: true });
    } catch {
        // If this blows up it's likely data in a comment or header line
        // (e.g. VCF files) so just split it by newline first then parse
        // each line individually.
        return chunkData
            .trim()
            .split("\n")
            .map((line) => {
                try {
                    const parsedLine = parse(line, { delimiter })[0];
                    return parsedLine || [line];
                } catch {
                    // Failing lines get passed through intact for row-level
                    // rendering/parsing.
                    return [line];
                }
            });
    }
}

/** Fits a parsed row to the number of columns. Single cells that can't be split, e.g. comments, stay as they are. */
export function fitRow(row: string[], columnCount: number): string[] {
    if (row.length === columnCount) {
        // pass through
        return row;
    } else if (row.length > columnCount) {
        // SAM file or like format with optional metadata included.
        return row.slice(0, columnCount - 1).concat([row.slice(columnCount - 1).join("\t")]);
    } else if (row.length === 1) {
        // Try to split by comma first
        let rowDataSplit = row[0]!.split(",");
        if (rowDataSplit.length === columnCount) {
            return rowDataSplit;
        }
        // Try to split by tab
        rowDataSplit = row[0]!.split("\t");
        if (rowDataSplit.length === columnCount) {
            return rowDataSplit;
        }
        // Try to split by space
        rowDataSplit = row[0]!.split(" ");
        if (rowDataSplit.length === columnCount) {
            return rowDataSplit;
        }
        return row;
    } else {
        // rowData.length is greater than one, but less than columnCount.  Render cells and pad tds.
        // Possibly a SAM file or like format with optional metadata missing.
        // Could also be a tabular file with a line with missing columns.
        return row.concat(Array(columnCount - row.length).fill(""));
    }
}
