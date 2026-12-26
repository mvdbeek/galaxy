import { getLocalVue } from "@tests/vitest/helpers";
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia } from "pinia";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { HttpResponse, useServerMock } from "@/api/client/__mocks__";
import { sanitizeHtml } from "@/directives/sanitizeHtml";

import DatasetPreview from "./DatasetPreview.vue";

const { server, http } = useServerMock();

const DATATYPES: Record<string, object> = {
    bed: { mimetype: "text/plain", chunkable: true },
    csv: { mimetype: "text/csv", chunkable: true },
    png: { mimetype: "image/png", chunkable: false },
    svg: { mimetype: "image/svg+xml", chunkable: false },
    tiff: { mimetype: "image/tiff", chunkable: false },
    txt: { mimetype: "text/plain", chunkable: false },
};

const displayRequests: URL[] = [];
const datatypeRequests: string[] = [];
let serverConfig: object = {};

function serveChunk(chunk: object, status = 200) {
    server.use(
        http.untyped.get("/api/datasets/:id/display", ({ request }) => {
            displayRequests.push(new URL(request.url));
            return HttpResponse.json(chunk, { status });
        }),
    );
}

async function mountPreview(dataset: object, count = 1) {
    const localVue = getLocalVue();
    const pinia = createPinia();
    const wrappers = Array.from({ length: count }, () =>
        mount(DatasetPreview as object, {
            localVue,
            pinia,
            propsData: {
                dataset: { id: "abc", name: "data", state: "ok", file_size: 100, peek: "stored peek", ...dataset },
            },
        }),
    );
    await flushPromises();
    await vi.waitFor(() => wrappers.forEach((wrapper) => expect(wrapper.text()).not.toContain("Loading preview")));
    return wrappers[0]!;
}

const cells = (wrapper: Awaited<ReturnType<typeof mountPreview>>) =>
    wrapper.findAll("tbody tr").map((tr) => tr.findAll("td").map((td) => td.text()));

describe("DatasetPreview", () => {
    beforeEach(() => {
        displayRequests.length = 0;
        datatypeRequests.length = 0;
        vi.mocked(sanitizeHtml).mockImplementation((html) => html ?? "");
        serverConfig = {};
        server.use(
            http.untyped.get("/api/configuration", () => HttpResponse.json(serverConfig)),
            http.untyped.get("/api/datatypes/:ext", ({ params }) => {
                datatypeRequests.push(params.ext as string);
                return HttpResponse.json(DATATYPES[params.ext as string]);
            }),
        );
    });

    it("shows images that browsers can render", async () => {
        const wrapper = await mountPreview({ file_ext: "png" });

        expect(wrapper.get("img").attributes("src")).toBe("/api/datasets/abc/display");
        expect(wrapper.get("img").attributes("alt")).toBe("Preview of data");
        expect(wrapper.text()).not.toContain("stored peek");
    });

    it.each([
        ["file size", { file_size: 23 * 1024 * 1024 }],
        ["pixel count", { metadata_width: "10000", metadata_height: "10000" }],
    ])("loads images with a large %s only when asked to", async (_, dataset) => {
        const wrapper = await mountPreview({ file_ext: "png", ...dataset });
        expect(wrapper.find("img").exists()).toBe(false);

        await wrapper.get("button").trigger("click");

        expect(wrapper.find("img").exists()).toBe(true);
    });

    it("shows the stored peek when the image can't be rendered", async () => {
        const wrapper = await mountPreview({ file_ext: "png" });

        await wrapper.get("img").trigger("error");

        expect(wrapper.find("img").exists()).toBe(false);
        expect(wrapper.get("pre.dataset-peek").text()).toBe("stored peek");
    });

    it.each([true, false])("shows SVG images if the server serves them as images: %s", async (served) => {
        serverConfig = { serve_xss_vulnerable_mimetypes: served };

        const wrapper = await mountPreview({ file_ext: "svg" });

        await vi.waitFor(() => expect(wrapper.find("img").exists()).toBe(served));
        expect(wrapper.find("pre.dataset-peek").exists()).toBe(!served);
    });

    it.each(["tiff", "txt"])("shows the stored peek of %s datasets", async (file_ext) => {
        const wrapper = await mountPreview({ file_ext });

        expect(wrapper.get("pre.dataset-peek").text()).toBe("stored peek");
    });

    it.each([{ state: "running" }, { purged: true }])("requests nothing for a dataset with %o", async (dataset) => {
        const wrapper = await mountPreview({ file_ext: "png", ...dataset });

        expect(wrapper.find("img").exists()).toBe(false);
        expect(datatypeRequests).toEqual([]);
    });

    it("shows the first lines of tables from the dataset instead of the stored peek", async () => {
        const lines = ["# a comment", "chr1\t1", "", "chr2\t2", "chr3\t3", "chr4\t4", "chr5\t5"];
        serveChunk({ ck_data: lines.join("\n"), offset: 1, data_line_offset: 0, column_names: ["Chrom", null] });

        const wrapper = await mountPreview({ file_ext: "bed", metadata_columns: 2 });

        expect(Object.fromEntries(displayRequests[0]!.searchParams)).toEqual({
            preview: "true",
            offset: "0",
            ck_size: "16384",
        });
        expect(wrapper.findAll("thead .column-number").map((number) => number.text())).toEqual(["1", "2"]);
        expect(wrapper.findAll("thead .column-name").map((name) => name.text())).toEqual(["Chrom"]);
        expect(cells(wrapper)).toEqual([["# a comment"], ["chr1", "1"], ["chr2", "2"], ["chr3", "3"], ["chr4", "4"]]);
        expect(wrapper.get("tbody td").attributes("colspan")).toBe("2");
        expect(wrapper.text()).not.toContain("stored peek");
    });

    it("limits columns and cell lengths", async () => {
        serveChunk({ ck_data: `${"x".repeat(1000)}${",y".repeat(59)}\n`, offset: 1, data_line_offset: 0 });

        const wrapper = await mountPreview({ file_ext: "csv", metadata_columns: 60 });

        expect(wrapper.findAll("thead th")).toHaveLength(50);
        expect(cells(wrapper)[0]).toHaveLength(50);
        expect(cells(wrapper)[0]![0]).toBe(`${"x".repeat(256)}…`);
    });

    it("shows markup in cells as text", async () => {
        serveChunk({ ck_data: "<b>1</b>\t2\n", offset: 1, data_line_offset: 0 });

        const wrapper = await mountPreview({ file_ext: "bed", metadata_columns: 2 });

        expect(cells(wrapper)).toEqual([["<b>1</b>", "2"]]);
    });

    it.each([
        ["fails to load", { err_msg: "cannot display", err_code: 0 }, 400],
        ["is empty", { ck_data: "", offset: 0, data_line_offset: 0 }, 200],
    ])("shows the stored peek when the table %s", async (_, response, status) => {
        serveChunk(response, status);

        const wrapper = await mountPreview({ file_ext: "bed", metadata_columns: 2 });

        expect(wrapper.get("pre.dataset-peek").text()).toBe("stored peek");
    });

    it("requests the details of a datatype once for datasets shown together", async () => {
        await mountPreview({ file_ext: "png" }, 3);

        expect(datatypeRequests).toEqual(["png"]);
    });
});
