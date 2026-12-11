import { createTestingPinia } from "@pinia/testing";
import { mount } from "@vue/test-utils";
import flushPromises from "flush-promises";
import { getLocalVue } from "tests/jest/helpers";
import { filterDatasetsLikeServer } from "tests/jest/mockDatasets";

import { useServerMock } from "@/api/client/__mocks__";

import DatasetList from "./DatasetList.vue";

const localVue = getLocalVue();

const { server, http } = useServerMock();

describe("DatasetList", () => {
    it("lists only datasets that are neither deleted nor purged", async () => {
        server.use(
            http.get("/api/datasets", ({ request, response }) => {
                return response(200).json(filterDatasetsLikeServer(request.url) as any);
            }),
            http.get("/api/histories/{history_id}", ({ response }) => {
                return response(200).json({ id: "history_id", name: "History" } as any);
            }),
        );

        const wrapper = mount(DatasetList as object, {
            localVue,
            pinia: createTestingPinia(),
        });
        await flushPromises();

        const listed = wrapper.findAll("#dataset-table tbody .name").wrappers.map((name) => name.text());
        expect(listed).toEqual(["live.fastq"]);
    });
});
