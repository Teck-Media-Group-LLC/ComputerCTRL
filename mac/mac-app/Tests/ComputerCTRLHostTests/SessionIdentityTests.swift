import XCTest
@testable import ComputerCTRLHost

final class SessionIdentityTests: XCTestCase {
    func testLeaseOwnerRequiresSessionAndProcessIdentity() {
        let owner = ControlLeaseOwner(sessionID: "shared-name", clientPID: 101)
        XCTAssertEqual(owner, ControlLeaseOwner(sessionID: "shared-name", clientPID: 101))
        XCTAssertNotEqual(owner, ControlLeaseOwner(sessionID: "shared-name", clientPID: 202))
        XCTAssertNotEqual(owner, ControlLeaseOwner(sessionID: "other-name", clientPID: 101))
        XCTAssertEqual(Set([
            owner,
            ControlLeaseOwner(sessionID: "shared-name", clientPID: 202),
            ControlLeaseOwner(sessionID: "other-name", clientPID: 101),
        ]).count, 3)
    }
}
