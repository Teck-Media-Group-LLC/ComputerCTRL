import CoreGraphics
import Foundation

struct SemanticElementFingerprint {
    let role: String
    let name: String
    let frame: CGRect?
    let actions: Set<String>
}

struct SemanticElementCandidate {
    let role: String
    let names: [String]
    let frame: CGRect?
    let actions: Set<String>
}

func semanticElementScore(
    expected: SemanticElementFingerprint,
    candidate: SemanticElementCandidate
) -> Double? {
    guard candidate.role == expected.role else { return nil }
    guard expected.name.isEmpty || candidate.names.contains(expected.name) else { return nil }
    var score = expected.name.isEmpty ? 10.0 : 100.0
    if let oldFrame = expected.frame, let newFrame = candidate.frame {
        let distance = hypot(newFrame.midX - oldFrame.midX, newFrame.midY - oldFrame.midY)
        if distance <= 6 { score += 60 }
        else if distance <= 30 { score += 45 }
        else if distance <= 100 { score += 20 }
        else if expected.name.isEmpty { score -= 80 }
        let oldArea = max(1, oldFrame.width * oldFrame.height)
        let newArea = max(1, newFrame.width * newFrame.height)
        score += max(0, 15 - abs(log(newArea / oldArea)) * 10)
    } else if expected.name.isEmpty {
        score -= 30
    }
    score += Double(candidate.actions.intersection(expected.actions).count * 4)
    return score
}

func uniqueSemanticMatchIndex(
    scores: [Double],
    minimum: Double,
    margin: Double = 15
) -> Int? {
    let ranked = scores.enumerated().sorted { $0.element > $1.element }
    guard let best = ranked.first, best.element >= minimum else { return nil }
    guard ranked.count == 1 || best.element - ranked[1].element >= margin else { return nil }
    return best.offset
}
