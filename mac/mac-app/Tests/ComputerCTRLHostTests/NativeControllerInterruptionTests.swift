import Darwin
import Foundation
import XCTest
@testable import ComputerCTRLHost

final class NativeControllerInterruptionTests: XCTestCase {
    func testUserPauseInterruptsInFlightWaitAndResumeRestoresGate() throws {
        let controller = NativeController()
        try controller.acquireLease(sessionID: "interruption-test", clientPID: getpid())

        let started = DispatchSemaphore(value: 0)
        let finished = expectation(description: "interruptible wait stopped")
        let resultLock = NSLock()
        var failure: RPCFailure?
        let beganAt = Date()

        DispatchQueue.global(qos: .userInitiated).async {
            started.signal()
            do {
                try controller.interruptibleSleep(5)
            } catch let caught as RPCFailure {
                resultLock.lock()
                failure = caught
                resultLock.unlock()
            } catch {
                XCTFail("Unexpected interruption error: \(error)")
            }
            finished.fulfill()
        }

        XCTAssertEqual(started.wait(timeout: .now() + 1), .success)
        Thread.sleep(forTimeInterval: 0.1)
        controller.pauseFromUser(reason: "Paused from menu bar")

        wait(for: [finished], timeout: 1)
        resultLock.lock()
        let observedFailure = failure
        resultLock.unlock()
        XCTAssertEqual(observedFailure?.code, "AUTOMATION_PAUSED")
        XCTAssertLessThan(Date().timeIntervalSince(beganAt), 0.75)
        XCTAssertTrue(controller.isPaused())

        controller.resumeFromUser()
        XCTAssertFalse(controller.isPaused())
        XCTAssertNoThrow(try controller.interruptibleSleep(0))
    }
}
