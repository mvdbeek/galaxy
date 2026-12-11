import { filterDatasetsLikeServer } from "tests/jest/mockDatasets";

import { useServerMock } from "@/api/client/__mocks__";

import { getDataset } from "./services";

const { server, http } = useServerMock();

describe("getDataset", () => {
    it("offers only datasets that are neither deleted nor purged", async () => {
        server.use(
            http.get("/api/datasets", ({ request, response }) => {
                return response(200).json(filterDatasetsLikeServer(request.url) as any);
            }),
        );

        const datasets = await getDataset("", "history_id");

        expect(datasets?.map((dataset) => dataset.name)).toEqual(["live.fastq"]);
    });
});
