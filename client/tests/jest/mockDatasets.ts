/** A live, a deleted and a purged dataset, for tests of `/api/datasets` consumers. */
export const DATASETS = [
    { id: "live", name: "live.fastq", deleted: false, purged: false },
    { id: "deleted", name: "deleted.fastq", deleted: true, purged: false },
    { id: "purged", name: "purged.fastq", deleted: true, purged: true },
].map((dataset) => ({
    ...dataset,
    history_id: "history_id",
    hid: 1,
    visible: true,
    state: "ok",
    extension: "fastqsanger",
    tags: [],
    update_time: "2025-01-01T00:00:00",
    history_content_type: "dataset",
}));

/**
 * Answer an `/api/datasets` request like the real endpoint would: apply the
 * boolean `deleted` / `purged` q/qv filters. Like the server, no filter means
 * deleted and purged datasets are included.
 */
export function filterDatasetsLikeServer(requestUrl: string) {
    const params = new URL(requestUrl).searchParams;
    const filters = params.getAll("q");
    const values = params.getAll("qv");
    return DATASETS.filter((dataset) =>
        filters.every((filter, index) => {
            if (filter === "deleted" || filter === "purged") {
                return String(dataset[filter]) === values[index];
            }
            return true;
        }),
    );
}
