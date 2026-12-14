from ctxmap.langs import extract


def test_generic_tuple_metatype_preserves_following_methods_and_calls():
    source = b"""enum Generator {
    static func summary() async {
        async let overview = summaryOverview()
        await withTaskGroup(of: (Int, Result<[SummaryBlock], Error>).self) { group in
            group.addTask { return work() }
        }
        let first = getParts()
        let second = getParts()
        finish()
    }
    private static func summaryOverview() async throws -> SummaryBlock {
        return make()
    }
}
"""
    symbols, edges = extract(source, "swift", "Generation.swift")
    methods = {s.qualname: (s.start_line, s.end_line) for s in symbols if s.kind == "function"}
    assert methods == {"Generator.summary": (2, 10), "Generator.summaryOverview": (11, 13)}
    calls = [(symbols[e.src].qualname, e.dst_name, e.line) for e in edges]
    assert ("Generator.summary", "summaryOverview", 3) in calls
    assert ("Generator.summary", "getParts", 7) in calls
    assert ("Generator.summary", "getParts", 8) in calls
    assert ("Generator.summaryOverview", "make", 12) in calls
