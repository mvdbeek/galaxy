import { createTestingPinia } from "@pinia/testing";
import { mount } from "@vue/test-utils";
import flushPromises from "flush-promises";
import { getLocalVue } from "tests/jest/helpers";
import { filterDatasetsLikeServer } from "tests/jest/mockDatasets";

import { useServerMock } from "@/api/client/__mocks__";

import HistoryDatasetPicker from "./HistoryDatasetPicker.vue";

const localVue = getLocalVue();

const { server, http } = useServerMock();

/** The dialog loads its rows from an items provider, a few ticks after the request resolves. */
async function waitUntil(condition: () => boolean) {
    for (let attempt = 0; attempt < 50 && !condition(); attempt++) {
        await new Promise((resolve) => setTimeout(resolve, 10));
        await flushPromises();
    }
    expect(condition()).toBe(true);
}

describe("HistoryDatasetPicker", () => {
    it("lists the most recently updated histories first by default", async () => {
        const historyRequests: URLSearchParams[] = [];
        server.use(
            http.get("/api/histories", ({ request, response }) => {
                historyRequests.push(new URL(request.url).searchParams);
                return response(200).json([]);
            }),
        );

        mount(HistoryDatasetPicker as object, {
            localVue,
            pinia: createTestingPinia(),
            attachTo: document.body,
        });
        await flushPromises();

        expect(historyRequests.length).toBeGreaterThan(0);
        const params = historyRequests[historyRequests.length - 1]!;
        expect(params.get("sort_by")).toBe("update_time");
        expect(params.get("sort_desc")).toBe("true");
    });

    it("offers only datasets that are neither deleted nor purged", async () => {
        server.use(
            http.get("/api/histories", ({ response }) => {
                return response(200).json([
                    { id: "history_id", name: "History", url: "/api/histories/history_id", count: 3 },
                ] as any);
            }),
            http.get("/api/datasets", ({ request, response }) => {
                return response(200).json(filterDatasetsLikeServer(request.url) as any);
            }),
        );

        mount(HistoryDatasetPicker as object, {
            localVue,
            pinia: createTestingPinia(),
            attachTo: document.body,
        });
        // The dialog is a modal, rendered outside the wrapper.
        const labels = () => Array.from(document.querySelectorAll(".selection-dialog-modal tbody [title^='label-']"));
        const historyLink = () => document.querySelector<HTMLElement>(".selection-dialog-modal tbody a");
        await waitUntil(() => historyLink() !== null);
        historyLink()!.click();
        await waitUntil(() => historyLink() === null && labels().length > 0);

        const offered = labels().map((label) => label.textContent?.trim());
        expect(offered).toEqual(["live.fastq"]);
    });
});
