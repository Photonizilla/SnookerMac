import Foundation
import CoreML
import SnookerCore

/// Where a learned model is looked for: the app's own resources first (the build script copies the compiled
/// models in), then the project's `AI/Models` for a harness run from the repository.
enum Models {
    /// The project's own `AI/Models`, found from the app bundle (`<project>/build/Snooker.app`) or from the
    /// working directory when the harness is run from the repository. Everything the learned player uses
    /// stays inside the project folder.
    static var directory: URL {
        let repo = Bundle.main.bundleURL.deletingLastPathComponent().deletingLastPathComponent()
        let fromBundle = repo.appendingPathComponent("AI/Models", isDirectory: true)
        if FileManager.default.fileExists(atPath: fromBundle.path) { return fromBundle }
        return URL(fileURLWithPath: FileManager.default.currentDirectoryPath)
            .appendingPathComponent("AI/Models", isDirectory: true)
    }

    static func url(_ name: String) -> URL {
        let inTheProject = directory.appendingPathComponent(name)
        if FileManager.default.fileExists(atPath: inTheProject.path) { return inTheProject }
        // The bundle's Resources copy, made by `Scripts/build-app.sh`, for an app run from elsewhere.
        if let resource = Bundle.main.resourceURL?.appendingPathComponent(name),
           FileManager.default.fileExists(atPath: resource.path) {
            return resource
        }
        return inTheProject
    }

    /// The version currently deployed for the two learned halves, as the studio recorded it. The same
    /// file travels into the app bundle so a moved app can still say which network it is playing.
    static var deployedVersionLabel: String? {
        let source = url("deployed.json")
        guard let data = try? Data(contentsOf: source),
              let record = try? JSONSerialization.jsonObject(with: data) as? [String: Any]
        else { return nil }
        let candidate = (record["candidate"] as? String).flatMap { $0.isEmpty ? nil : $0 }
        let decider = (record["decider"] as? String).flatMap { $0.isEmpty ? nil : $0 }
        switch (decider, candidate) {
        case let (decider?, candidate?) where decider == candidate:
            return decider
        case let (decider?, candidate?):
            return "D \(decider) / S \(candidate)"
        case let (decider?, nil):
            return decider
        case let (nil, candidate?):
            return candidate
        default:
            return nil
        }
    }
}

/// The learned value function, when there is one to hand: a small network that reads a position's
/// features and answers with the points the player at the table is expected to score from it.
///
/// It lives in the app rather than in `SnookerCore` on purpose. The core is pure logic — physics, rules,
/// the search — and can be tested without a model file; the app is what knows how to load a Core ML
/// model, and it hands the player a plain closure. A build with no model in it is the player the game
/// has always had.
enum LearnedValue {

    /// Loads a model and returns the function the player asks for, or nil if it will not load.
    ///
    /// `computeUnits: .cpuAndNeuralEngine` is the whole point of doing this on a Mac: Core ML puts the
    /// network where it runs best out of the two, and `describe` reports where it went. It is asked for a
    /// **compiled** model (`.mlmodelc`) or a package to compile on the spot, so that the harness can be
    /// pointed at a freshly exported `.mlpackage` without adding it to the project first.
    static func load(path: String, describe: Bool = true) -> ((PositionFeatures) -> Double)? {
        let source = URL(fileURLWithPath: path)
        do {
            let compiled = source.pathExtension == "mlmodelc"
                ? source
                : try MLModel.compileModel(at: source)
            let configuration = MLModelConfiguration()
            configuration.computeUnits = .cpuAndNeuralEngine
            let model = try MLModel(contentsOf: compiled, configuration: configuration)
            if describe { describeThePlan(of: compiled, configuration: configuration) }
            let shape = [1, NSNumber(value: PositionFeatures.count)]
            return { features in
                guard let input = try? MLMultiArray(shape: shape, dataType: .float32) else { return 0 }
                for (index, value) in features.values.enumerated() {
                    input[index] = NSNumber(value: value)
                }
                let provider = try? MLDictionaryFeatureProvider(
                    dictionary: ["position": MLFeatureValue(multiArray: input)])
                guard let provider,
                      let output = try? model.prediction(from: provider),
                      let value = output.featureValue(for: "value") else { return 0 }
                if let array = value.multiArrayValue, array.count > 0 {
                    return array[0].doubleValue
                }
                return value.doubleValue
            }
        } catch {
            print("could not load the learned value from \(path): \(error)")
            return nil
        }
    }

    /// Asks Core ML where the model's operations would run — the Neural Engine, the GPU or the CPU — and
    /// says so. It is the difference between a model that is *allowed* on the Neural Engine and one that
    /// is actually put there: an operation Core ML cannot hand to it takes the whole graph off it.
    static func describeThePlan(of url: URL, configuration: MLModelConfiguration) {
        guard #available(macOS 14.4, *) else { return }
        var counts: [String: Int] = [:]
        var allowed: [String: Int] = [:]
        let done = DispatchSemaphore(value: 0)
        Task {
            defer { done.signal() }
            do {
                let plan = try await MLComputePlan.load(contentsOf: url, configuration: configuration)
                guard case .program(let program) = plan.modelStructure,
                      let main = program.functions["main"] else { return }
                for operation in main.block.operations {
                    let usage = plan.deviceUsage(for: operation)
                    switch usage?.preferred {
                    case .neuralEngine: counts["the Neural Engine", default: 0] += 1
                    case .gpu: counts["the GPU", default: 0] += 1
                    case .cpu: counts["the CPU", default: 0] += 1
                    default: counts["nothing", default: 0] += 1
                    }
                    // What the operation **could** run on, which is the other half of the answer: a
                    // preferred CPU with the Neural Engine supported is a cost decision, not a refusal.
                    for device in usage?.supported ?? [] {
                        switch device {
                        case .neuralEngine: allowed["the Neural Engine", default: 0] += 1
                        case .gpu: allowed["the GPU", default: 0] += 1
                        case .cpu: allowed["the CPU", default: 0] += 1
                        @unknown default: allowed["something else", default: 0] += 1
                        }
                    }
                }
            } catch {
                counts["unknown (\(error))"] = 1
            }
        }
        guard done.wait(timeout: .now() + 20) == .success else {
            print("the model: Core ML did not answer in time about where it would run")
            return
        }
        let summary = counts.sorted { $0.value > $1.value }
            .map { "\($0.value) on \($0.key)" }
            .joined(separator: ", ")
        let support = allowed.sorted { $0.value > $1.value }
            .map { "\($0.value) can run on \($0.key)" }
            .joined(separator: ", ")
        print("the model: \(summary)" + (support.isEmpty ? "" : "; \(support)"))
    }

}

/// The learned **policy**: a network that reads a position — every ball on the table, the ball on, the
/// score — and answers with the whole stroke. The angle, the strength, both spins and the lift are each
/// the network's, and the search is not asked for a shot while one is loaded.
///
/// The model is a Core ML program with one input (`position`, `PositionFeatures`) and one output (`shot`):
/// `sin(angle), cos(angle), power, side, vertical, elevation ÷ 45°`. The angle is a pair rather than a
/// number so that the wrap at ±180° is not a cliff for the network to fall off; the pair is normalised at
/// inference and turned back into an angle with `atan2`.
enum LearnedPolicy {

    /// The last model that failed to load, with Core ML's own message. The studio and the game use
    /// this to say *which* half is missing rather than only that the learned player fell back.
    private(set) static var lastLoadError: String?
    static func clearLoadError() { lastLoadError = nil }

    /// The lift the sixth output is scaled by: the search's own lifts run to 20°, and this leaves room
    /// without asking a network for a cue stood on end.
    static let maximumLift = 45 * Double.pi / 180

    /// Loads a policy and returns the function the player asks for, or nil if it will not load.
    static func load(path: String, describe: Bool = true) -> ((PositionFeatures) -> Shot?)? {
        let source = URL(fileURLWithPath: path)
        do {
            let compiled = source.pathExtension == "mlmodelc"
                ? source
                : try MLModel.compileModel(at: source)
            let configuration = MLModelConfiguration()
            configuration.computeUnits = .cpuAndNeuralEngine
            let model = try MLModel(contentsOf: compiled, configuration: configuration)
            if describe { LearnedValue.describeThePlan(of: compiled, configuration: configuration) }
            let shape = [1, NSNumber(value: PositionFeatures.count)]
            return { features in
                guard let input = try? MLMultiArray(shape: shape, dataType: .float32) else { return nil }
                for (index, value) in features.values.enumerated() {
                    input[index] = NSNumber(value: value)
                }
                guard let provider = try? MLDictionaryFeatureProvider(
                        dictionary: ["position": MLFeatureValue(multiArray: input)]),
                      let output = try? model.prediction(from: provider),
                      let shot = output.featureValue(for: "shot")?.multiArrayValue,
                      shot.count >= 6 else { return nil }
                return Shot(angle: atan2(shot[0].doubleValue, shot[1].doubleValue),
                            power: shot[2].doubleValue,
                            side: shot[3].doubleValue,
                            vertical: shot[4].doubleValue,
                            elevation: shot[5].doubleValue * maximumLift)
            }
        } catch {
            lastLoadError = "Shot policy model at \(path): \(error)"
            print("could not load the learned policy from \(path): \(error)")
            return nil
        }
    }

    /// The **all-decisions** model: one Core ML program whose output is the twelve action logits, the six
    /// stroke numbers, the sixty-four placement logits and the six colour logits — 88 numbers. The masks in
    /// the situation are applied to the logits here, so what comes back is an action the rules allow, with
    /// every number of the stroke the network's.
    static func loadEverything(path: String, describe: Bool = true)
        -> ((PolicySituation) -> ComputerPlayer.Action?)? {
        let source = URL(fileURLWithPath: path)
        do {
            let compiled = source.pathExtension == "mlmodelc"
                ? source
                : try MLModel.compileModel(at: source)
            let configuration = MLModelConfiguration()
            configuration.computeUnits = .cpuAndNeuralEngine
            let model = try MLModel(contentsOf: compiled, configuration: configuration)
            if describe { LearnedValue.describeThePlan(of: compiled, configuration: configuration) }
            let shape = [1, NSNumber(value: PolicySituation.count)]
            let colours = BallColor.coloursInAscendingOrder
            return { situation in
                guard let input = try? MLMultiArray(shape: shape, dataType: .float32) else { return nil }
                let values = situation.values
                for (index, value) in values.enumerated() { input[index] = NSNumber(value: value) }
                guard let provider = try? MLDictionaryFeatureProvider(
                        dictionary: ["position": MLFeatureValue(multiArray: input)]),
                      let output = try? model.prediction(from: provider),
                      let decision = output.featureValue(for: "decision")?.multiArrayValue,
                      decision.count >= 88 else { return nil }
                func numbers(from start: Int, count: Int) -> [Double] {
                    (0..<count).map { decision[start + $0].doubleValue }
                }
                func best(_ logits: [Double], maskedBy mask: [Float]) -> Int? {
                    var bestIndex: Int?
                    var bestValue = -Double.greatestFiniteMagnitude
                    for (index, value) in logits.enumerated() where index < mask.count && mask[index] > 0 {
                        if value > bestValue { bestValue = value; bestIndex = index }
                    }
                    return bestIndex
                }
                let kind = best(numbers(from: 0, count: PolicySituation.actionCount).map { $0 },
                                maskedBy: situation.actions)
                guard let kind else { return nil }
                let stroke = numbers(from: PolicySituation.actionCount, count: 6)
                guard stroke.count == 6 else { return nil }
                let shot = Shot(angle: atan2(stroke[0], stroke[1]),
                                power: stroke[2], side: stroke[3], vertical: stroke[4],
                                elevation: stroke[5] * maximumLift)
                switch kind {
                case 0:
                    return .shoot(ComputerPlayer.legalShot(shot))
                case 1:
                    let placementStart = PolicySituation.actionCount + 6
                    let cells = numbers(from: placementStart, count: PolicySituation.placementCount)
                    guard let cell = best(cells, maskedBy: situation.placements) else { return nil }
                    return .placeCueBall(PolicySituation.placementPoint(cell))
                case 2, 3:
                    let colourStart = PolicySituation.actionCount + 6 + PolicySituation.placementCount
                    let mask = kind == 3 ? situation.freeBalls : situation.colours
                    guard let index = best(numbers(from: colourStart, count: colours.count),
                                           maskedBy: mask), index < colours.count else { return nil }
                    return kind == 3 ? .takeAFreeBall(colours[index]) : .nominateColour(colours[index])
                case 4: return .declineTheFreeBall
                case 5: return .playFromHere
                case 6: return .askTheOffenderToPlayAgain
                case 7: return .replaceTheBalls
                case 8: return .claimTheFrame
                case 9: return .reRack
                default: return nil
                }
            }
        } catch {
            lastLoadError = "Decider model at \(path): \(error)"
            print("could not load the all-decisions policy from \(path): \(error)")
            return nil
        }
    }

    /// The **candidate-conditioned** model: one position and one proposed shot in, a score and the stroke
    /// out. Every candidate is scored, and the highest-scoring one supplies the shot the network gives —
    /// the geometry only proposed the lines.
    static func loadCandidate(path: String, describe: Bool = true)
        -> ((PolicySituation, [ShotCandidate]) -> Shot?)? {
        let source = URL(fileURLWithPath: path)
        do {
            let compiled = source.pathExtension == "mlmodelc"
                ? source
                : try MLModel.compileModel(at: source)
            let configuration = MLModelConfiguration()
            configuration.computeUnits = .cpuAndNeuralEngine
            let model = try MLModel(contentsOf: compiled, configuration: configuration)
            if describe { LearnedValue.describeThePlan(of: compiled, configuration: configuration) }
            let shape = [1, NSNumber(value: PolicySituation.candidateCount)]
            return { situation, candidates in
                var bestScore = -Double.greatestFiniteMagnitude
                var bestShot: Shot?
                for candidate in candidates {
                    guard let input = try? MLMultiArray(shape: shape, dataType: .float32) else {
                        continue
                    }
                    for (index, value) in situation.candidateValues(candidate).enumerated() {
                        input[index] = NSNumber(value: value)
                    }
                    guard let provider = try? MLDictionaryFeatureProvider(
                            dictionary: ["position": MLFeatureValue(multiArray: input)]),
                          let output = try? model.prediction(from: provider),
                          let choice = output.featureValue(for: "decision")?.multiArrayValue,
                          choice.count >= 7 else { continue }
                    let score = choice[0].doubleValue
                    if score > bestScore {
                        bestScore = score
                        // The aim head is the **turn from the candidate's own line**, so a swerve can be
                        // aimed any number of degrees off the proposal.
                        let turn = atan2(choice[1].doubleValue, choice[2].doubleValue)
                        bestShot = Shot(angle: candidate.shot.angle + turn,
                                        power: choice[3].doubleValue,
                                        side: choice[4].doubleValue,
                                        vertical: choice[5].doubleValue,
                                        elevation: choice[6].doubleValue * maximumLift)
                    }
                }
                return bestShot
            }
        } catch {
            lastLoadError = "Stroke model at \(path): \(error)"
            print("could not load the candidate policy from \(path): \(error)")
            return nil
        }
    }

    /// The **Shooter-conditioned** model: one position and one geometric proposal in, a score and the
    /// cue ball's desired resting point out. The Shooter, rather than the network, chooses the stroke.
    static func loadShooterTarget(path: String, describe: Bool = true)
        -> ((PolicySituation, [ShotCandidate]) -> Shooter.Request?)? {
        let source = URL(fileURLWithPath: path)
        do {
            let compiled = source.pathExtension == "mlmodelc"
                ? source
                : try MLModel.compileModel(at: source)
            let configuration = MLModelConfiguration()
            configuration.computeUnits = .cpuAndNeuralEngine
            let model = try MLModel(contentsOf: compiled, configuration: configuration)
            if describe { LearnedValue.describeThePlan(of: compiled, configuration: configuration) }
            let shape = [1, NSNumber(value: PolicySituation.candidateCount)]
            let probeInput = try MLMultiArray(shape: shape, dataType: .float32)
            let probe = try model.prediction(from: MLDictionaryFeatureProvider(
                dictionary: ["position": MLFeatureValue(multiArray: probeInput)]))
            guard probe.featureValue(for: "decision")?.multiArrayValue?.count == 3 else {
                lastLoadError = "Shooter model at \(path): expected a three-number score/target output"
                return nil
            }
            return { situation, candidates in
                var bestScore = -Double.greatestFiniteMagnitude
                var best: Shooter.Request?
                for candidate in candidates {
                    guard let input = try? MLMultiArray(shape: shape, dataType: .float32) else {
                        continue
                    }
                    for (index, value) in situation.candidateValues(candidate).enumerated() {
                        input[index] = NSNumber(value: value)
                    }
                    guard let provider = try? MLDictionaryFeatureProvider(
                            dictionary: ["position": MLFeatureValue(multiArray: input)]),
                          let output = try? model.prediction(from: provider),
                          let decision = output.featureValue(for: "decision")?.multiArrayValue,
                          decision.count == 3 else { continue }
                    let score = decision[0].doubleValue
                    if score > bestScore {
                        let x = min(1, max(0, decision[1].doubleValue)) * Table.length
                        let y = min(1, max(0, decision[2].doubleValue)) * Table.width
                        let margin = Table.ballRadius
                        bestScore = score
                        best = Shooter.Request(
                            candidate: candidate,
                            cueBallTarget: Vec2(min(Table.length - margin, max(margin, x)),
                                                min(Table.width - margin, max(margin, y))))
                    }
                }
                return best
            }
        } catch {
            lastLoadError = "Shooter model at \(path): \(error)"
            print("could not load the Shooter model from \(path): \(error)")
            return nil
        }
    }

    /// A sampled Model action. Model has two PPO factors: a categorical choice over the geometry's
    /// candidates, and a two-dimensional cue-ball target in logit space. The candidate rows are retained
    /// so the updated Model can rescore exactly the choices that were available during the rollout.
    struct PPOModelSample {
        var request: Shooter.Request
        var candidateInputs: [[Float]]
        var oldScores: [Float]
        var selectedIndex: Int
        var oldTargetMeans: [Float]
        var targetActions: [Float]
    }

    static func loadShooterTargetSampled(
        path: String,
        temperature: Double,
        targetSigma: Double,
        uniform: @escaping () -> Double,
        normal: @escaping () -> Double,
        describe: Bool = false
    ) -> ((PolicySituation, [ShotCandidate]) -> PPOModelSample?)? {
        let source = URL(fileURLWithPath: path)
        do {
            let compiled = source.pathExtension == "mlmodelc"
                ? source
                : try MLModel.compileModel(at: source)
            let configuration = MLModelConfiguration()
            configuration.computeUnits = .cpuAndNeuralEngine
            let model = try MLModel(contentsOf: compiled, configuration: configuration)
            if describe { LearnedValue.describeThePlan(of: compiled, configuration: configuration) }
            let shape = [1, NSNumber(value: PolicySituation.candidateCount)]
            return { situation, candidates in
                guard !candidates.isEmpty else { return nil }
                var inputs: [[Float]] = []
                var scores: [Double] = []
                var targets: [(x: Double, y: Double)] = []
                for candidate in candidates {
                    let values = situation.candidateValues(candidate)
                    guard let input = try? MLMultiArray(shape: shape, dataType: .float32) else {
                        return nil
                    }
                    for (index, value) in values.enumerated() {
                        input[index] = NSNumber(value: value)
                    }
                    guard let provider = try? MLDictionaryFeatureProvider(
                            dictionary: ["position": MLFeatureValue(multiArray: input)]),
                          let output = try? model.prediction(from: provider),
                          let decision = output.featureValue(for: "decision")?.multiArrayValue,
                          decision.count == 3 else { return nil }
                    inputs.append(values)
                    scores.append(decision[0].doubleValue / max(0.05, temperature))
                    targets.append((decision[1].doubleValue, decision[2].doubleValue))
                }
                // Sample the candidate from the temperature-controlled Model distribution.
                let maximum = scores.max() ?? 0
                let weights = scores.map { exp($0 - maximum) }
                let total = weights.reduce(0, +)
                let draw = min(1 - 1e-12, max(0, uniform())) * total
                var cumulative = 0.0
                var chosen = 0
                for index in weights.indices {
                    cumulative += weights[index]
                    chosen = index
                    if cumulative >= draw { break }
                }

                func clamp(_ value: Double, low: Double, high: Double) -> Double {
                    min(high, max(low, value))
                }
                func logit(_ value: Double) -> Double {
                    let p = clamp(value, low: 1e-5, high: 1 - 1e-5)
                    return log(p / (1 - p))
                }
                let oldTargetMeans = [logit(targets[chosen].x), logit(targets[chosen].y)]
                let targetActions = oldTargetMeans.map { $0 + targetSigma * normal() }
                let sigmoid = { (value: Double) in 1 / (1 + exp(-value)) }
                let x = sigmoid(targetActions[0]) * Table.length
                let y = sigmoid(targetActions[1]) * Table.width
                let margin = Table.ballRadius
                let target = Vec2(min(Table.length - margin, max(margin, x)),
                                  min(Table.width - margin, max(margin, y)))
                return PPOModelSample(
                    request: Shooter.Request(candidate: candidates[chosen], cueBallTarget: target),
                    candidateInputs: inputs,
                    oldScores: scores.map(Float.init),
                    selectedIndex: chosen,
                    oldTargetMeans: oldTargetMeans.map(Float.init),
                    targetActions: targetActions.map(Float.init))
            }
        } catch {
            lastLoadError = "PPO Model at \(path): \(error)"
            print("could not load the PPO Model from \(path): \(error)")
            return nil
        }
    }

    /// The learned **Shooter**: full position, chosen geometry and cue-ball target in; aim turn, power,
    /// side spin, vertical spin and lift out.
    static func loadShooter(path: String, describe: Bool = true)
        -> Shooter.Policy? {
        let source = URL(fileURLWithPath: path)
        do {
            let compiled = source.pathExtension == "mlmodelc"
                ? source
                : try MLModel.compileModel(at: source)
            let configuration = MLModelConfiguration()
            configuration.computeUnits = .cpuAndNeuralEngine
            let model = try MLModel(contentsOf: compiled, configuration: configuration)
            if describe { LearnedValue.describeThePlan(of: compiled, configuration: configuration) }
            let shape = [1, NSNumber(value: PolicySituation.candidateCount + 2)]
            return { situation, request in
                guard let input = try? MLMultiArray(shape: shape, dataType: .float32) else {
                    return nil
                }
                var values = situation.candidateValues(request.candidate)
                values.append(Float(request.cueBallTarget.x / Table.length))
                values.append(Float(request.cueBallTarget.y / Table.width))
                for (index, value) in values.enumerated() { input[index] = NSNumber(value: value) }
                guard let provider = try? MLDictionaryFeatureProvider(
                        dictionary: ["position": MLFeatureValue(multiArray: input)]),
                      let output = try? model.prediction(from: provider),
                      let decision = output.featureValue(for: "decision")?.multiArrayValue,
                      decision.count == 6 else { return nil }
                let turn = atan2(decision[0].doubleValue, decision[1].doubleValue)
                return Shot(angle: request.candidate.shot.angle + turn,
                            power: decision[2].doubleValue,
                            side: decision[3].doubleValue,
                            vertical: decision[4].doubleValue,
                            elevation: decision[5].doubleValue * maximumLift)
            }
        } catch {
            lastLoadError = "Shooter at \(path): \(error)"
            print("could not load the Shooter from \(path): \(error)")
            return nil
        }
    }

    /// A sampled Shooter action and the numbers PPO needs to score that action again after an update.
    /// The five unconstrained controls are: aim turn, power logit, side-spin atanh, vertical-spin atanh
    /// and lift logit. Sampling in that space keeps the deployed six-output network unchanged.
    struct PPOShotSample {
        var inputs: [Float]
        var oldMeans: [Float]
        var actions: [Float]
        var shot: Shot
    }

    static func loadShooterSampled(
        path: String,
        aimSigma: Double,
        powerSigma: Double,
        spinSigma: Double,
        liftSigma: Double,
        normal: @escaping () -> Double,
        describe: Bool = false
    ) -> ((PolicySituation, Shooter.Request) -> PPOShotSample?)? {
        let source = URL(fileURLWithPath: path)
        do {
            let compiled = source.pathExtension == "mlmodelc"
                ? source
                : try MLModel.compileModel(at: source)
            let configuration = MLModelConfiguration()
            configuration.computeUnits = .cpuAndNeuralEngine
            let model = try MLModel(contentsOf: compiled, configuration: configuration)
            if describe { LearnedValue.describeThePlan(of: compiled, configuration: configuration) }
            let shape = [1, NSNumber(value: PolicySituation.candidateCount + 2)]
            return { situation, request in
                guard let input = try? MLMultiArray(shape: shape, dataType: .float32) else {
                    return nil
                }
                var values = situation.candidateValues(request.candidate)
                values.append(Float(request.cueBallTarget.x / Table.length))
                values.append(Float(request.cueBallTarget.y / Table.width))
                for (index, value) in values.enumerated() { input[index] = NSNumber(value: value) }
                guard let provider = try? MLDictionaryFeatureProvider(
                        dictionary: ["position": MLFeatureValue(multiArray: input)]),
                      let output = try? model.prediction(from: provider),
                      let decision = output.featureValue(for: "decision")?.multiArrayValue,
                      decision.count == 6 else { return nil }

                func clamp(_ value: Double, low: Double, high: Double) -> Double {
                    min(high, max(low, value))
                }
                func logit(_ value: Double) -> Double {
                    let p = clamp(value, low: 1e-5, high: 1 - 1e-5)
                    return log(p / (1 - p))
                }
                func atanh(_ value: Double) -> Double {
                    0.5 * log((1 + clamp(value, low: -1 + 1e-5, high: 1 - 1e-5))
                              / (1 - clamp(value, low: -1 + 1e-5, high: 1 - 1e-5)))
                }
                let turn = atan2(decision[0].doubleValue, decision[1].doubleValue)
                let means = [turn, logit(decision[2].doubleValue),
                             atanh(decision[3].doubleValue), atanh(decision[4].doubleValue),
                             logit(decision[5].doubleValue)]
                let sigmas = [aimSigma, powerSigma, spinSigma, spinSigma, liftSigma]
                let actions = zip(means, sigmas).map { mean, sigma in mean + sigma * normal() }
                let sigmoid = { (value: Double) in 1 / (1 + exp(-value)) }
                let shot = Shot(
                    angle: request.candidate.shot.angle + actions[0],
                    power: sigmoid(actions[1]),
                    side: tanh(actions[2]),
                    vertical: tanh(actions[3]),
                    elevation: sigmoid(actions[4]) * maximumLift)
                return PPOShotSample(
                    inputs: values,
                    oldMeans: means.map(Float.init),
                    actions: actions.map(Float.init),
                    shot: shot)
            }
        } catch {
            lastLoadError = "PPO Shooter at \(path): \(error)"
            print("could not load the PPO Shooter from \(path): \(error)")
            return nil
        }
    }
}
