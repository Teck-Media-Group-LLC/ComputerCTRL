import CoreGraphics
import XCTest
@testable import ComputerCTRLHost

final class SemanticElementMatcherTests: XCTestCase {
    func testRoleNameAndNearbyFrameProduceStrongMatch() {
        let expected = SemanticElementFingerprint(
            role: "push button", name: "Create",
            frame: CGRect(x: 100, y: 100, width: 80, height: 30),
            actions: ["AXPress"]
        )
        let candidate = SemanticElementCandidate(
            role: "push button", names: ["Create"],
            frame: CGRect(x: 102, y: 101, width: 80, height: 30),
            actions: ["AXPress"]
        )
        XCTAssertGreaterThan(semanticElementScore(expected: expected, candidate: candidate)!, 170)
    }

    func testWrongRoleOrNameCannotHeal() {
        let expected = SemanticElementFingerprint(
            role: "push button", name: "Create", frame: nil, actions: []
        )
        XCTAssertNil(semanticElementScore(
            expected: expected,
            candidate: SemanticElementCandidate(
                role: "label", names: ["Create"], frame: nil, actions: []
            )
        ))
        XCTAssertNil(semanticElementScore(
            expected: expected,
            candidate: SemanticElementCandidate(
                role: "push button", names: ["Delete"], frame: nil, actions: []
            )
        ))
    }

    func testAmbiguousMatchesFailClosed() {
        XCTAssertNil(uniqueSemanticMatchIndex(scores: [170, 164], minimum: 100))
        XCTAssertEqual(uniqueSemanticMatchIndex(scores: [170, 130], minimum: 100), 0)
        XCTAssertNil(uniqueSemanticMatchIndex(scores: [80], minimum: 100))
    }

}
