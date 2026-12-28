import Foundation
import AppKit
import SpriteKit
import SnookerCore

/// The computer player, headless: no window, no picture, just frames played out and counted.
///
/// The playing is `ComputerMatch`'s, in the core, where it can be tested; what is here is the printing —
/// the log of a frame, the tally of a run of them, and the timing that says what thinking costs.
enum ComputerOpponent {

    /// What a run of frames came to.
    struct Tally {
        var framesPlayed = 0
        var strokes = 0
        var pots = 0
        var fouls = 0
        var misses = 0
        /// Points scored over the whole run, added up frame by frame.
        var points = [0, 0]
        var highestBreak = [0, 0]
        var framesWon = [0, 0]
        var rollouts = 0
        var seconds = 0.0
        var unfinished = 0
        var trouble: [String] = []

        var potRate: Double { strokes == 0 ? 0 : Double(pots) / Double(strokes) }
        var foulsPerHundredStrokes: Double { strokes == 0 ? 0 : 100 * Double(fouls) / Double(strokes) }
        var pointsPerPlayerPerFrame: Double {
            framesPlayed == 0 ? 0 : Double(points[0] + points[1]) / Double(2 * framesPlayed)
        }
        var millisecondsPerStroke: Double { strokes == 0 ? 0 : 1000 * seconds / Double(strokes) }
        var shotsPerDecision: Double { strokes == 0 ? 0 : Double(rollouts) / Double(strokes) }

        var summary: String {
            [
                "frames              \(framesPlayed)  (\(unfinished) unfinished)",
                "strokes             \(strokes)",
                "pots                \(pots)  (\(String(format: "%.0f", potRate * 100))% of strokes)",
                "fouls               \(fouls)  (\(String(format: "%.1f", foulsPerHundredStrokes)) per 100 strokes)",
                "misses called       \(misses)",
                "points scored       \(points[0]) – \(points[1]) over the run",
                "points a frame      \(String(format: "%.1f", pointsPerPlayerPerFrame)) a player",
                "highest breaks      \(highestBreak[0]) and \(highestBreak[1])",
                "frames won          \(framesWon[0]) – \(framesWon[1])",
                "shots played out    \(rollouts)  (\(String(format: "%.0f", shotsPerDecision)) a decision)",
                "wall clock          \(String(format: "%.1f", seconds)) s  (\(String(format: "%.0f", millisecondsPerStroke)) ms a decision)",
            ].joined(separator: "\n")
        }
    }

    static func name(of player: Int) -> String { player == 0 ? "Computer A" : "Computer B" }

    /// The cue action a **self-play** round is played with: σ = 0.03° of aim error on every shot. A network
    /// trained only on shots played without a miss learns a world without misses — the states it visits are
    /// perfect — so the round itself is played by a fallible cue, and the data comes from that player.
    static let selfPlayAimError = 0.03 * Double.pi / 180

    // MARK: - Playing frames

    private static func loadShotModels(_ path: String?, shooterPath: String?, describe: Bool = true)
        -> (target: ((PolicySituation, [ShotCandidate]) -> Shooter.Request?)?,
            shooter: Shooter.Policy?,
            legacy: ((PolicySituation, [ShotCandidate]) -> Shot?)?) {
        guard let path else { return (nil, nil, nil) }
        let target = LearnedPolicy.loadShooterTarget(path: path, describe: describe)
        let directory = URL(fileURLWithPath: path).deletingLastPathComponent()
        let inferredShooter = ["Shooter2.mlmodelc", "Shooter.mlmodelc"]
            .map { directory.appendingPathComponent($0).path }
            .first { FileManager.default.fileExists(atPath: $0) }
        let shooterFile = shooterPath ?? inferredShooter
        let shooter = target == nil ? nil
            : shooterFile.flatMap { LearnedPolicy.loadShooter(path: $0, describe: describe) }
        let legacy = target == nil
            ? LearnedPolicy.loadCandidate(path: path, describe: describe)
            : nil
        return (target, shooter, legacy)
    }

    static func playFrames(_ count: Int, options: Options) -> Int32 {
        let learned = valueFunction(for: options)
        let policy = options.policyPath.flatMap { LearnedPolicy.load(path: $0) }
        let decider = options.deciderPath.flatMap { LearnedPolicy.loadEverything(path: $0) }
        let shotModels = loadShotModels(options.candidatePolicyPath, shooterPath: options.shooterPath)
        let verbose = options.verbose
        var random = SeededRandom(seed: options.seed ^ 0xC0FFEE)
        let unit: () -> Double = { random.unit() }
        var tally = Tally()
        let start = Date()
        for frame in 0..<max(1, count) {
            if verbose { print("\n——— frame \(frame + 1) ———") }
            let frameStart = Date()
            var reportedStrokes = 0
            var scores = [0, 0]
            let report = ComputerMatch.playFrame(
                firstPlayer: frame % 2,
                difficulty: options.difficulty,
                configure: { player in
                    player.valueOfPosition = learned
                    player.policy = policy
                    player.decideEverything = decider
                    player.shotTargetPolicy = shotModels.target
                    player.shooterPolicy = shotModels.shooter
                    player.shotPolicy = shotModels.legacy
                    dress(player, with: options, random: unit)
                }
            ) { event in
                switch event {
                case .action(let player, let description):
                    if verbose { print("      \(name(of: player)): \(description)") }
                case .stroke(let player, let number, let description, let potted, let foul,
                             let missed, let after, let breakScore):
                    reportedStrokes = number
                    scores = after
                    guard verbose else { return }
                    var line = String(format: "%4d. %@: %@", number, name(of: player), description)
                    if let foul {
                        line += "   ⚠️ foul: \(foul)\(missed ? " and a miss" : "")"
                    } else if potted > 0 {
                        line += "   ➜ \(potted) potted"
                    }
                    line += "   \(after[0])–\(after[1])"
                    if breakScore > 0 { line += "  (break \(breakScore))" }
                    print(line)
                case .frameOver(let winner, let final):
                    if verbose {
                        let result = winner.map { "to \(name(of: $0))" } ?? "unfinished"
                        print("      frame \(result) \(final[0])–\(final[1])")
                    }
                case .trouble(let message):
                    print("      ⚠️ \(message)")
                }
            }

            tally.framesPlayed += 1
            tally.strokes += reportedStrokes
            tally.pots += report.pots
            tally.fouls += report.fouls
            tally.misses += report.misses
            tally.rollouts += report.rollouts
            tally.seconds += Date().timeIntervalSince(frameStart)
            tally.points[0] += scores[0]
            tally.points[1] += scores[1]
            tally.trouble += report.trouble
            if !report.finished { tally.unfinished += 1 }
            for who in 0...1 {
                tally.highestBreak[who] = max(tally.highestBreak[who], report.highestBreak[who])
            }
            if let winner = report.winner { tally.framesWon[winner] += 1 }
        }
        print("")
        print(tally.summary)
        print("total wall clock    \(String(format: "%.1f", Date().timeIntervalSince(start))) s")
        for line in tally.trouble.prefix(10) { print("trouble: \(line)") }
        return tally.trouble.isEmpty || options.allowTrouble ? 0 : 1
    }

    // MARK: - Learning a policy

    /// One sample of a policy dataset: a position, the stroke the teacher chose there, and what the stroke
    /// turned out to be worth. The last four are filled in after the stroke — `won` only when the frame is.
    struct PolicySample {
        var features: [Float]
        var labels: [Float]
        var points: Float = 0
        var foul: Float = 0
        var kept: Float = 0
        var won: Float = 0
    }

    /// What the network is asked to give back for a stroke: the aim as a **pair** — so the wrap at ±180° is
    /// not a cliff — then the strength, both spins and the lift as a fraction of `LearnedPolicy.maximumLift`.
    static func policyLabels(_ shot: Shot) -> [Float] {
        [Float(sin(shot.angle)), Float(cos(shot.angle)), Float(shot.power), Float(shot.side),
         Float(shot.vertical), Float(shot.elevation / LearnedPolicy.maximumLift)]
    }

    /// The file is `SNOOKERPC1`, a count, a stride, then the features, the six labels and the four outcomes.
    static func writePolicySamples(_ samples: [PolicySample], to path: String) -> Bool {
        var data = Data()
        data.append(contentsOf: Array("SNOOKERPC1".utf8))
        func put(_ value: UInt32) {
            withUnsafeBytes(of: value.littleEndian) { data.append(contentsOf: $0) }
        }
        func put(_ value: Float) {
            withUnsafeBytes(of: value.bitPattern.littleEndian) { data.append(contentsOf: $0) }
        }
        put(UInt32(samples.count))
        put(UInt32(PositionFeatures.count + 6 + 4))
        for sample in samples {
            for value in sample.features { put(value) }
            for value in sample.labels { put(value) }
            for value in [sample.points, sample.foul, sample.kept, sample.won] { put(value) }
        }
        do {
            try data.write(to: URL(fileURLWithPath: path))
            return true
        } catch {
            print("could not write \(path): \(error)")
            return false
        }
    }

    /// **Supervised**: the current Hard player's own shots, recorded where it plays them. The teacher runs
    /// with no aim error so that the target is the shot it *chose* and not that run's draw of the miss; the
    /// network is given the position's features with the Hard cue action in them, and the σ is applied to
    /// the network's own shot when it is played.
    static func exportPolicy(path: String, options: Options) -> Int32 {
        let start = Date()
        var samples: [PolicySample] = []
        for frame in 0..<options.frames {
            let driver = FrameDriver(playerNames: ["A", "B"])
            driver.game.decideTheDraw = { frame % 2 }
            // A layout to start from, different every frame: a teacher with no aim error plays the same
            // opening frame after frame, and a dataset of six of those is a dataset of one position.
            let layout = generatedPositions(count: 1, reds: min(15, options.reds),
                                            seed: options.seed &+ UInt64(frame) &* 7919)[0]
            driver.load(layout)
            let players = [ComputerPlayer(playerIndex: 0, difficulty: .hard),
                           ComputerPlayer(playerIndex: 1, difficulty: .hard)]
            for player in players {
                player.aimError = 0
                player.decideTheDraw = { frame % 2 }
            }
            var frameSamples: [(index: Int, who: Int)] = []
            var strokes = 0
            while !driver.game.state.frameOver, strokes < 500 {
                let who = driver.game.state.currentPlayer
                let action = players[who].nextAction(for: driver)
                if case .shoot(let shot) = action {
                    samples.append(PolicySample(
                        features: PositionFeatures.of(driver.game.state,
                                                      aimError: options.cueAction).values,
                        labels: policyLabels(shot)))
                    frameSamples.append((samples.count - 1, who))
                    strokes += 1
                }
                guard ComputerMatch.apply(action, to: driver) else {
                    if options.verbose {
                        print("  stopped: \(action) in \(driver.mode),"
                                + " pending \(String(describing: driver.game.state.pending))")
                    }
                    break
                }
                if case .shoot = action, let index = frameSamples.last?.index {
                    samples[index].points = Float(driver.lastResult?.pointsScored ?? 0)
                    samples[index].foul = driver.lastResult?.foul != nil ? 1 : 0
                    samples[index].kept = driver.game.state.currentPlayer == who ? 1 : 0
                }
            }
            if let winner = driver.game.state.winner {
                for sample in frameSamples where sample.who == winner { samples[sample.index].won = 1 }
            }
            if options.verbose {
                print("  frame \(frame + 1) of \(options.frames): \(strokes) strokes,"
                        + " \(driver.game.state.scores[0])–\(driver.game.state.scores[1]),"
                        + " \(samples.count) samples, \(String(format: "%.0f", Date().timeIntervalSince(start))) s")
            }
        }
        guard writePolicySamples(samples, to: path) else { return 1 }
        print("wrote \(samples.count) policy samples to \(path)")
        return 0
    }

    /// **Self-play**: the learned policy plays itself, and the current Hard player labels every position the
    /// policy actually visits. The states are the policy's — that is the distribution it has to be good on;
    /// the targets are the strong player's — that is what it is being taught. The policy's own strokes,
    /// their points and whether it kept the table, are recorded with each sample so that later training can
    /// weight or filter with them.
    static func selfPlay(path: String, options: Options) -> Int32 {
        guard let policyPath = options.policyPath,
              let policy = LearnedPolicy.load(path: policyPath) else {
            print("--ai-selfplay needs --policy <a model that loads>")
            return 2
        }
        let start = Date()
        var samples: [PolicySample] = []
        for frame in 0..<options.frames {
            let driver = FrameDriver(playerNames: ["A", "B"])
            driver.game.decideTheDraw = { frame % 2 }
            let learners = [ComputerPlayer(playerIndex: 0, difficulty: .hard),
                            ComputerPlayer(playerIndex: 1, difficulty: .hard)]
            let teachers = [ComputerPlayer(playerIndex: 0, difficulty: .hard),
                            ComputerPlayer(playerIndex: 1, difficulty: .hard)]
            for player in learners {
                player.policy = policy
                player.aimError = options.selfPlayAimError
                player.decideTheDraw = { frame % 2 }
            }
            for teacher in teachers {
                teacher.aimError = 0
                teacher.decideTheDraw = { frame % 2 }
                if options.aimSweep { teacher.aimAdjustments = [-15, -7, -3, 3, 7, 15].map { degrees in degrees * Double.pi / 180 } }
            }
            var frameSamples: [(index: Int, who: Int)] = []
            var strokes = 0
            while !driver.game.state.frameOver, strokes < 500 {
                let who = driver.game.state.currentPlayer
                let action = learners[who].nextAction(for: driver)
                if case .shoot = action {
                    if case .shoot(let target) = teachers[who].nextAction(for: driver) {
                        samples.append(PolicySample(
                            features: PositionFeatures.of(driver.game.state,
                                                          aimError: options.cueAction).values,
                            labels: policyLabels(target)))
                        frameSamples.append((samples.count - 1, who))
                    }
                    strokes += 1
                }
                guard ComputerMatch.apply(action, to: driver) else { break }
                if case .shoot = action, let index = frameSamples.last?.index {
                    samples[index].points = Float(driver.lastResult?.pointsScored ?? 0)
                    samples[index].foul = driver.lastResult?.foul != nil ? 1 : 0
                    samples[index].kept = driver.game.state.currentPlayer == who ? 1 : 0
                }
            }
            if let winner = driver.game.state.winner {
                for sample in frameSamples where sample.who == winner { samples[sample.index].won = 1 }
            }
            if options.verbose {
                print("  frame \(frame + 1) of \(options.frames): \(strokes) strokes,"
                        + " \(driver.game.state.scores[0])–\(driver.game.state.scores[1]),"
                        + " \(samples.count) samples, \(String(format: "%.0f", Date().timeIntervalSince(start))) s")
            }
        }
        guard writePolicySamples(samples, to: path) else { return 1 }
        print("wrote \(samples.count) self-play policy samples to \(path)")
        return 0
    }

    // MARK: - Every decision, from the network

    /// One sample of the **all-decisions** dataset: what the network sees, the action the Hard player took,
    /// and the numbers for whichever head that action uses.
    struct AllPolicySample {
        var inputs: [Float]
        var action: Float
        var shot = [Float](repeating: 0, count: 6)
        var placement: Float = 0
        var colour: Float = 0
        var points: Float = 0
        var foul: Float = 0
        var kept: Float = 0
        var won: Float = 0
        /// The highest break the sample's own player made in that frame: the weight a break-weighted
        /// self-play round learns from — a decision that was part of a 40 break is worth more than one that
        /// was part of a 4.
        var highestBreak: Float = 0
    }

    /// The action classes, in the order `PolicySituation.actions` uses them.
    static func policyAction(_ action: ComputerPlayer.Action)
        -> (kind: Int, shot: [Float], placement: Int, colour: Int)? {
        let noShot = [Float](repeating: 0, count: 6)
        switch action {
        case .shoot(let shot): return (0, policyLabels(shot), 0, 0)
        case .placeCueBall(let point): return (1, noShot, PolicySituation.placementCell(for: point), 0)
        case .nominateColour(let colour): return (2, noShot, 0, colourIndex(colour))
        case .takeAFreeBall(let colour): return (3, noShot, 0, colourIndex(colour))
        case .declineTheFreeBall: return (4, noShot, 0, 0)
        case .playFromHere: return (5, noShot, 0, 0)
        case .askTheOffenderToPlayAgain: return (6, noShot, 0, 0)
        case .replaceTheBalls: return (7, noShot, 0, 0)
        case .claimTheFrame: return (8, noShot, 0, 0)
        case .reRack: return (9, noShot, 0, 0)
        case .wait: return nil
        }
    }

    static func colourIndex(_ colour: BallColor) -> Int {
        BallColor.coloursInAscendingOrder.firstIndex(of: colour) ?? 0
    }

    // MARK: - A policy over the proposed shots

    /// One candidate row: the position plus one proposed shot, whether the teacher chose it, and the
    /// teacher's stroke — the six numbers the network is asked to replace the candidate's with.
    struct CandidateSample {
        var inputs: [Float]
        var label: Float
        /// The cue ball's desired resting point, normalised over the playing area.
        var target: [Float]
        /// The teacher's final stroke controls, used to train the neural Shooter.
        var shot: [Float]
        /// The frame's outcome for the player who took the shot: the weight a self-play round learns from.
        var won: Float = 0
        var highestBreak: Float = 0
        /// Teacher/simulator value of the cue ball's resting position, normalized to roughly -1...1.
        var positionScore: Float = 0
        var successful: Float = 0
        var fouled: Float = 0
    }

    /// `SNOOKERST4`: count, stride; candidate inputs, label, cue-ball target, stroke labels, followed by
    /// frame, positional-quality and shot-success outcomes.
    static func writeCandidateSamples(_ samples: [CandidateSample], to path: String) -> Bool {
        var data = Data()
        data.append(contentsOf: Array("SNOOKERST4".utf8))
        func put(_ value: UInt32) {
            withUnsafeBytes(of: value.littleEndian) { data.append(contentsOf: $0) }
        }
        func put(_ value: Float) {
            withUnsafeBytes(of: value.bitPattern.littleEndian) { data.append(contentsOf: $0) }
        }
        put(UInt32(samples.count))
        put(UInt32(PolicySituation.candidateCount + 1 + 2 + 6 + 5))
        for sample in samples {
            for value in sample.inputs { put(value) }
            put(sample.label)
            for value in sample.target { put(value) }
            for value in sample.shot { put(value) }
            put(sample.won)
            put(sample.highestBreak)
            put(sample.positionScore)
            put(sample.successful)
            put(sample.fouled)
        }
        do {
            try data.write(to: URL(fileURLWithPath: path))
            return true
        } catch {
            print("could not write \(path): \(error)")
            return false
        }
    }

    /// **Supervised**, candidate-conditioned: at every shot the Hard player took, the geometry's proposals
    /// are recorded as input rows, the one the teacher chose is labelled, and the teacher's stroke is the
    /// target. The network never sees a position without its candidates.
    static func exportCandidates(path: String, options: Options) -> Int32 {
        let start = Date()
        var samples: [CandidateSample] = []
        var positions = 0
        for frame in 0..<options.frames {
            let driver = FrameDriver(playerNames: ["A", "B"])
            driver.game.decideTheDraw = { frame % 2 }
            loadTheStart(of: frame, into: driver, options: options)
            let teachers = [ComputerPlayer(playerIndex: 0, difficulty: .hard),
                            ComputerPlayer(playerIndex: 1, difficulty: .hard)]
            for teacher in teachers {
                teacher.aimError = 0
                teacher.decideTheDraw = { frame % 2 }
                if options.aimSweep { teacher.aimAdjustments = [-15, -7, -3, 3, 7, 15].map { degrees in degrees * Double.pi / 180 } }
            }
            var decisions = 0
            while !driver.game.state.frameOver, decisions < 500 {
                let who = driver.game.state.currentPlayer
                let teacher = teachers[who]
                let situation = teacher.policySituation(for: driver)
                let action = teacher.nextAction(for: driver)
                var targetRows: Range<Int>?
                if case .shoot(let shot) = action {
                    let candidates = teacher.policyCandidates(for: driver)
                    if !candidates.isEmpty {
                        var wanted: (ball: Int, pocket: PocketID)?
                        if let intent = teacher.lastIntent,
                           case .pot(let ball, let pocket, _) = intent { wanted = (ball, pocket) }
                        var bestIndex = 0
                        var bestCost = Double.greatestFiniteMagnitude
                        for (index, candidate) in candidates.enumerated() {
                            var cost = ShotGeometry.angleBetween(candidate.shot.angle, shot.angle)
                            if let wanted, case .pot(let ball, let pocket, _) = candidate.intent {
                                // The aim sweep can move the chosen shot 15° off its candidate, which is
                                // more than the angle between two pockets of the same ball: the pocket
                                // has to be matched first, or the label becomes a different shot.
                                cost += ball == wanted.ball ? -0.05 : 0.8
                                cost += pocket == wanted.pocket ? -0.02 : 0.8
                            } else if wanted != nil {
                                cost += 0.8
                            }
                            if cost < bestCost { bestCost = cost; bestIndex = index }
                        }
                        let shotTarget = policyLabels(shot)
                        let first = samples.count
                        for (index, candidate) in candidates.enumerated() {
                            samples.append(CandidateSample(
                                inputs: situation.candidateValues(candidate),
                                label: index == bestIndex ? 1 : 0,
                                target: [0, 0], shot: shotTarget))
                        }
                        targetRows = first..<samples.count
                        positions += 1
                    }
                }
                decisions += 1
                let applied = ComputerMatch.apply(action, to: driver)
                if applied, case .shoot = action, let targetRows {
                    let cue = driver.game.state.ballPositions[BallID.cue]
                        ?? Vec2(Table.length / 2, Table.centreY)
                    let target = [Float(cue.x / Table.length), Float(cue.y / Table.width)]
                    for index in targetRows { samples[index].target = target }
                }
                guard applied else { break }
            }
            if options.verbose {
                print("  frame \(frame + 1) of \(options.frames): \(positions) positions,"
                        + " \(samples.count) candidate rows, \(String(format: "%.0f", Date().timeIntervalSince(start))) s")
            }
        }
        guard writeCandidateSamples(samples, to: path) else { return 1 }
        print("wrote \(samples.count) candidate rows for \(positions) positions to \(path)")
        return 0
    }

    /// **Positional**, spin-rich candidate data. For each teacher-selected potting geometry, controlled
    /// power/follow/draw/side variants are played through the real physics. Successful and failed variants
    /// are retained, with the resulting cue-ball position and the exact player's next-position value.
    static func exportPosition(path: String, options: Options) -> Int32 {
        let start = Date()
        var samples: [CandidateSample] = []
        var positions = 0
        var successful = 0
        for frame in 0..<options.frames {
            let driver = FrameDriver(playerNames: ["A", "B"])
            driver.game.decideTheDraw = { frame % 2 }
            // Positional training needs a legal pot before it can simulate spin variants. Throat starts
            // give every frame a known target ball and pocket while still varying cut, power and cue path.
            loadAThroatStart(of: frame, into: driver, options: options)
            var controlled = driver.game.state
            controlled.currentPlayer = 0
            driver.load(controlled)
            let teacher = ComputerPlayer(playerIndex: 0, difficulty: .exact)
            teacher.aimError = 0
            teacher.decideTheDraw = { frame % 2 }
            var decisions = 0
            while !driver.game.state.frameOver, decisions < 300 {
                let situation = teacher.policySituation(for: driver)
                let action = teacher.nextAction(for: driver)
                if case .shoot(let teacherShot) = action, driver.canStrike,
                   case .pot(let targetBall, let targetPocket, _)? = teacher.lastIntent {
                    let candidates = teacher.policyCandidates(for: driver)
                    let matches = candidates.filter {
                        if case .pot(let ball, let pocket, _) = $0.intent {
                            return ball == targetBall && pocket == targetPocket
                        }
                        return false
                    }
                    if let candidate = matches.min(by: {
                        ShotGeometry.angleBetween($0.shot.angle, teacherShot.angle)
                            < ShotGeometry.angleBetween($1.shot.angle, teacherShot.angle)
                    }) {
                        positions += 1
                        let base = candidate.shot
                        var variants = [
                            teacherShot,
                            Shot(angle: base.angle, power: min(1, base.power * 0.70),
                                 side: 0, vertical: -0.45, elevation: base.elevation),
                            Shot(angle: base.angle, power: min(1, base.power * 0.90),
                                 side: 0, vertical: -0.25, elevation: base.elevation),
                            Shot(angle: base.angle, power: min(1, base.power * 1.15),
                                 side: 0, vertical: 0.25, elevation: base.elevation),
                            Shot(angle: base.angle, power: min(1, base.power * 1.45),
                                 side: 0, vertical: 0.50, elevation: base.elevation),
                            Shot(angle: base.angle + 0.002, power: base.power,
                                 side: -0.25, vertical: 0, elevation: base.elevation),
                            Shot(angle: base.angle - 0.002, power: base.power,
                                 side: 0.25, vertical: 0, elevation: base.elevation),
                            Shot(angle: base.angle + 0.002, power: min(1, base.power * 0.85),
                                 side: -0.20, vertical: -0.35, elevation: base.elevation),
                            Shot(angle: base.angle - 0.002, power: min(1, base.power * 1.20),
                                 side: 0.20, vertical: 0.35, elevation: base.elevation),
                        ]
                        if options.positionCushion {
                            variants += [
                                Shot(angle: base.angle + 0.004, power: min(1, base.power * 1.10),
                                     side: -0.45, vertical: -0.20, elevation: base.elevation),
                                Shot(angle: base.angle - 0.004, power: min(1, base.power * 1.10),
                                     side: 0.45, vertical: -0.20, elevation: base.elevation),
                                Shot(angle: base.angle + 0.003, power: min(1, base.power * 1.30),
                                     side: -0.40, vertical: 0.40, elevation: base.elevation),
                                Shot(angle: base.angle - 0.003, power: min(1, base.power * 1.30),
                                     side: 0.40, vertical: 0.40, elevation: base.elevation),
                            ]
                        }
                        for variant in variants {
                            guard let outcome = teacher.playOutcome(of: variant, in: driver, error: 0),
                                  let leaf = outcome.leaf else { continue }
                            let isPotted = outcome.potted.contains(targetBall)
                            let cue = leaf.ballPositions[BallID.cue]
                            let target: [Float]
                            if let cue {
                                target = [Float(cue.x / Table.length), Float(cue.y / Table.width)]
                            } else {
                                target = [0.5, 0.5]
                            }
                            let score = Float(max(-1, min(1, outcome.value / 200)))
                            samples.append(CandidateSample(
                                inputs: situation.candidateValues(candidate),
                                label: isPotted ? 1 : 0,
                                target: target,
                                shot: policyLabels(variant),
                                positionScore: score,
                                successful: isPotted ? 1 : 0,
                                fouled: outcome.foul == nil ? 0 : 1))
                            if isPotted { successful += 1 }
                        }
                    }
                }
                decisions += 1
                guard ComputerMatch.apply(action, to: driver) else { break }
            }
            if options.verbose {
                print("  positional frame \(frame + 1): \(positions) geometries, "
                      + "\(samples.count) samples, \(successful) successful variants")
            }
        }
        guard writeCandidateSamples(samples, to: path) else { return 1 }
        print("wrote \(samples.count) positional candidate rows "
              + "(\(successful) successful) from \(positions) geometries to \(path)")
        return samples.isEmpty ? 1 : 0
    }

    // MARK: - Accuracy drills

    struct AccuracyDrillPosition: Codable {
        var id: Int
        var x: Double
        var y: Double
    }

    struct AccuracyDrillShot: Codable {
        var angle: Double
        var power: Double
        var side: Double
        var vertical: Double
        var elevation: Double
    }

    struct AccuracyDrill: Codable {
        var id: String
        var split: String
        var positions: [AccuracyDrillPosition]
        var ballsOnTable: [Int]
        var initialReds: Int
        var redsRemaining: Int
        var ballOn: String
        var targetBall: Int
        var targetPocket: String
        var teacherShot: AccuracyDrillShot
        /// Where the Exact teacher's stroke left the cue ball. The Shooter is evaluated against this
        /// proposed target directly, without asking Model to choose the geometry again.
        var cueBallTarget: AccuracyDrillPosition?
    }

    struct AccuracyDrillFile: Codable {
        var version: Int
        var created: String
        var drills: [AccuracyDrill]
    }

    struct AccuracyDrillResult: Codable {
        var id: String
        var split: String
        var targetBall: Int
        var targetPocket: String
        var attempted: Bool
        var targetPotted: Bool
        var targetFirstContact: Bool
        var foul: Bool
        var cueBallPotted: Bool
        var points: Int
        /// Distance from the cue ball's actual resting point to the Shooter drill's requested target.
        var cueBallTargetDistance: Double?
    }

    struct AccuracyReportFile: Codable {
        var mode: String
        var model: String
        var drills: [AccuracyDrillResult]
    }

    /// Build a fixed accuracy drill set. Every position is a legal match-like layout with a variable
    /// number of balls. Half the positions put the target ball in a throat; the rest are ordinary random
    /// frames. The rule-based Exact player chooses the pocket and cue-ball target, and only positions where
    /// it actually found a pot of the required target become drills.
    static func buildAccuracyDrills(path: String, options: Options) -> Int32 {
        var drills: [AccuracyDrill] = []
        let wanted = max(1, options.frames)
        let trainingCount = max(1, Int(Double(wanted) * 0.8))
        var attempt = 0
        while drills.count < wanted, attempt < wanted * 12 {
            let driver = FrameDriver(playerNames: ["A", "B"])
            let requiredTarget: Int?
            if attempt % 2 == 0 {
                requiredTarget = loadAThroatStart(of: attempt, into: driver, options: options)
            } else {
                loadARandomMatchStart(of: attempt, into: driver, options: options)
                requiredTarget = nil
            }
            var controlled = driver.game.state
            controlled.currentPlayer = 0
            driver.load(controlled)
            let teacher = ComputerPlayer(playerIndex: 0, difficulty: .exact)
            teacher.aimError = 0
            teacher.decideTheDraw = { 0 }
            let action = teacher.nextAction(for: driver)
            attempt += 1
            guard case .shoot(let shot) = action,
                  let intent = teacher.lastIntent,
                  case .pot(let ball, let pocket, _) = intent,
                  requiredTarget.map({ $0 == ball }) ?? true else { continue }
            let state = driver.game.state
            func appendDrill(_ candidateShot: Shot, _ played: ComputerPlayer.Outcome) -> Bool {
                guard let cuePosition = played.leaf?.ballPositions[BallID.cue] else { return false }
                let positions = state.ballsOnTable.sorted().compactMap { id -> AccuracyDrillPosition? in
                    guard let position = state.ballPositions[id] else { return nil }
                    return AccuracyDrillPosition(id: id, x: position.x, y: position.y)
                }
                let ballOn: String
                switch state.ballOn {
                case .red: ballOn = "red"
                case .anyColour: ballOn = "anyColour"
                case .colourOfSequence(let colour): ballOn = "sequence:\(colour.rawValue)"
                }
                let split = ["train", "validation"].contains(options.drillSplit)
                    ? options.drillSplit
                    : (drills.count < trainingCount ? "train" : "validation")
                drills.append(AccuracyDrill(
                    id: String(format: "drill-%04d", drills.count),
                    split: split,
                    positions: positions,
                    ballsOnTable: state.ballsOnTable.sorted(),
                    initialReds: state.initialRedCount,
                    redsRemaining: state.redsRemaining,
                    ballOn: ballOn,
                    targetBall: ball,
                    targetPocket: pocket.rawValue,
                    teacherShot: AccuracyDrillShot(
                        angle: candidateShot.angle, power: candidateShot.power,
                        side: candidateShot.side, vertical: candidateShot.vertical,
                        elevation: candidateShot.elevation),
                    cueBallTarget: AccuracyDrillPosition(
                        id: BallID.cue, x: cuePosition.x, y: cuePosition.y)))
                if options.verbose {
                    print(String(
                        format: "  drill %d of %d: target %d into %@, power %.2f, side %+.2f, vertical %+.2f",
                        drills.count, wanted, ball, pocket.rawValue,
                        candidateShot.power, candidateShot.side, candidateShot.vertical))
                }
                return true
            }

            if options.spinRichDrills {
                let candidates = teacher.policyCandidates(for: driver)
                guard let base = candidates.first(where: {
                    guard case .pot(let candidateBall, let candidatePocket, _) = $0.intent else {
                        return false
                    }
                    return candidateBall == ball && candidatePocket == pocket
                })?.shot else { continue }
                var random = SeededRandom(seed: options.seed &+ UInt64(attempt) &* 104_729)
                var variants = spinRichVariants(of: base)
                variants.shuffle(using: &random)
                for variant in variants where drills.count < wanted {
                    guard let outcome = teacher.playOutcome(of: variant, in: driver, error: 0),
                          max(abs(variant.side), abs(variant.vertical)) >= 0.5,
                          outcome.firstContact == ball,
                          outcome.potted.contains(ball),
                          outcome.foul == nil,
                          outcome.leaf?.ballPositions[BallID.cue] != nil else { continue }
                    _ = appendDrill(variant, outcome)
                }
            } else {
                guard let played = teacher.playOutcome(of: shot, in: driver, error: 0),
                      played.firstContact == ball,
                      played.potted.contains(ball) else { continue }
                _ = appendDrill(shot, played)
            }
        }
        let file = AccuracyDrillFile(version: 1,
                                     created: ISO8601DateFormatter().string(from: Date()),
                                     drills: drills)
        do {
            let url = URL(fileURLWithPath: path)
            try FileManager.default.createDirectory(at: url.deletingLastPathComponent(),
                                                    withIntermediateDirectories: true)
            let data = try JSONEncoder().encode(file)
            try data.write(to: url)
        } catch {
            print("could not write accuracy drills to \(path): \(error)")
            return 1
        }
        let trains = drills.filter { $0.split == "train" }.count
        let validations = drills.filter { $0.split == "validation" }.count
        print("wrote \(drills.count) accuracy drills (\(trains) training, "
              + "\(validations) validation) to \(path)")
        return drills.isEmpty ? 1 : 0
    }

    /// Controlled spin-rich variants around a verified potting line. Every shot has substantial side,
    /// vertical or combined spin, and the list deliberately spans light, normal, hard and excessive
    /// strength relative to the geometry's own required power.
    private static func spinRichVariants(of base: Shot) -> [Shot] {
        let demands: [(side: Double, vertical: Double, powerScale: Double, powerFloor: Double)] = [
            (0.55, 0.00, 0.70, 0.10),
            (-0.55, 0.00, 1.00, 0.16),
            (0.00, -0.55, 0.75, 0.12),
            (0.00, 0.55, 1.10, 0.18),
            (0.65, 0.00, 1.30, 0.32),
            (0.00, -0.70, 1.45, 0.40),
            (0.50, 0.50, 1.00, 0.22),
            (-0.50, -0.50, 1.40, 0.38),
            (0.55, -0.55, 1.70, 0.50),
            (-0.55, 0.55, 2.20, 0.62),
        ]
        return demands.map { demand in
            // Side spin squirts the cue ball away from the tip's side. Put that small known amount
            // back into the aim so the controlled variant still points the object ball at the pocket.
            Shot(angle: base.angle - 0.022 * demand.side,
                 power: min(1, max(0.03, max(base.power * demand.powerScale, demand.powerFloor))),
                 side: demand.side, vertical: demand.vertical, elevation: base.elevation)
        }
    }

    private static func state(from drill: AccuracyDrill) -> GameState {
        var state = GameState(playerNames: ["A", "B"], redCount: max(0, drill.initialReds))
        state.ballsOnTable = Set(drill.ballsOnTable)
        state.ballPositions = Dictionary(uniqueKeysWithValues:
            drill.positions.map { ($0.id, Vec2($0.x, $0.y)) })
        state.redsRemaining = drill.redsRemaining
        switch drill.ballOn {
        case "red": state.ballOn = .red
        case "anyColour": state.ballOn = .anyColour
        default:
            let raw = drill.ballOn.replacingOccurrences(of: "sequence:", with: "")
            state.ballOn = .colourOfSequence(BallColor(rawValue: raw) ?? .black)
        }
        state.currentPlayer = 0
        state.cueBallInHand = false
        state.pending = nil
        state.frameOver = false
        state.winner = nil
        state.scores = [0, 0]
        return state
    }

    /// Measure the candidate/stroke model on the fixed drill set. Each drill is one physical shot; the
    /// report says whether the designated ball was potted, first contact was correct, and whether the
    /// stroke fouled. The model is forced to shoot; the drill has already selected a target.
    static func measureAccuracy(path: String, options: Options) -> Int32 {
        guard let reportPath = options.reportPath else {
            print("--ai-accuracy needs --report <path>")
            return 2
        }
        let shotModels = loadShotModels(options.candidatePolicyPath,
                                        shooterPath: options.shooterPath, describe: false)
        let directShooter = options.shooterPath.flatMap {
            LearnedPolicy.loadShooter(path: $0, describe: false)
        }
        guard directShooter != nil || (shotModels.target != nil && shotModels.shooter != nil)
                || shotModels.legacy != nil else {
            print("--ai-accuracy needs --candidate-policy <model> that loads")
            return 2
        }
        let drills: AccuracyDrillFile
        do {
            let data = try Data(contentsOf: URL(fileURLWithPath: path))
            drills = try JSONDecoder().decode(AccuracyDrillFile.self, from: data)
        } catch {
            print("could not read accuracy drills from \(path): \(error)")
            return 2
        }
        let aimError = options.accuracyErrorDegrees * Double.pi / 180
        var results: [AccuracyDrillResult] = []
        for drill in drills.drills {
            let driver = FrameDriver(playerNames: ["A", "B"])
            driver.load(state(from: drill))
            let player = ComputerPlayer(playerIndex: 0, difficulty: .exact)
            player.aimError = aimError
            player.shotTargetPolicy = shotModels.target
            player.shooterPolicy = shotModels.shooter
            player.shotPolicy = shotModels.legacy
            let action: ComputerPlayer.Action
            var directDrill = false
            if let directShooter, let target = drill.cueBallTarget,
               let pocket = PocketID(rawValue: drill.targetPocket) {
                let situation = player.policySituation(for: driver)
                let candidates = player.policyCandidates(for: driver)
                let matching = candidates.filter {
                    guard case .pot(let ball, let candidatePocket, _) = $0.intent else { return false }
                    return ball == drill.targetBall && candidatePocket == pocket
                }
                let candidate = matching.min {
                    ShotGeometry.angleBetween($0.shot.angle, drill.teacherShot.angle)
                        < ShotGeometry.angleBetween($1.shot.angle, drill.teacherShot.angle)
                }
                if let candidate,
                   let shot = directShooter(situation,
                                            Shooter.Request(candidate: candidate,
                                                            cueBallTarget: Vec2(target.x, target.y))) {
                    action = .shoot(shot)
                    directDrill = true
                } else {
                    action = .wait
                }
            } else {
                action = player.nextAction(for: driver)
            }
            var attempted = false
            var potted = false
            var first = false
            var foul = false
            var cuePotted = false
            var points = 0
            var targetDistance: Double?
            if case .shoot(let shot) = action {
                attempted = true
                let played = directDrill
                    ? player.theShotAsItWillBePlayed(ComputerPlayer.legalShot(shot))
                    : shot
                driver.shoot(angle: played.angle, power: played.power, side: played.side,
                             vertical: played.vertical, elevation: played.elevation)
                driver.runStrokeToRest(lookingAfterTheCue: true)
                potted = driver.lastStroke?.potted.contains(drill.targetBall) ?? false
                first = driver.lastStroke?.firstContacts == [drill.targetBall]
                foul = driver.lastResult?.foul != nil
                cuePotted = driver.lastStroke?.cueBallPotted ?? false
                points = driver.lastResult?.pointsScored ?? 0
                if let target = drill.cueBallTarget,
                   let cue = driver.game.state.ballPositions[BallID.cue] {
                    targetDistance = cue.distance(to: Vec2(target.x, target.y))
                }
            }
            results.append(AccuracyDrillResult(
                id: drill.id, split: drill.split, targetBall: drill.targetBall,
                targetPocket: drill.targetPocket, attempted: attempted,
                targetPotted: potted, targetFirstContact: first,
                foul: foul, cueBallPotted: cuePotted, points: points,
                cueBallTargetDistance: targetDistance))
        }
        let report = AccuracyReportFile(mode: "accuracy",
                                        model: options.shooterPath ?? options.candidatePolicyPath ?? "",
                                        drills: results)
        do {
            let url = URL(fileURLWithPath: reportPath)
            try FileManager.default.createDirectory(at: url.deletingLastPathComponent(),
                                                    withIntermediateDirectories: true)
            let data = try JSONEncoder().encode(report)
            try data.write(to: url)
        } catch {
            print("could not write accuracy report to \(reportPath): \(error)")
            return 1
        }
        let attempted = results.filter(\.attempted).count
        let pots = results.filter(\.targetPotted).count
        let firsts = results.filter(\.targetFirstContact).count
        let fouls = results.filter(\.foul).count
        print("accuracy: \(pots)/\(attempted) target pots, \(firsts) first contacts, "
              + "\(fouls) fouls over \(results.count) drills")
        return 0
    }

    /// Where a generated frame begins, cycled three ways: the **rack** (the cue ball is in hand, so the
    /// teacher makes a placement decision), a random **mid-frame** layout, and the **colours-only** endgame.
    /// More of the same random layout does not teach the administrative heads anything; a different start
    /// does.
    private static func generatedPositions(count: Int, reds: Int, seed: UInt64) -> [GameState] {
        do {
            return try PositionGenerator.positions(count: count, reds: reds, seed: seed)
        } catch {
            fatalError("Position generation failed: \(error)")
        }
    }

    static func loadTheStart(of frame: Int, into driver: FrameDriver, options: Options) {
        if options.throatPositions {
            loadAThroatStart(of: frame, into: driver, options: options)
            return
        }
        switch frame % 3 {
        case 0:
            driver.game.beginFrame(startingPlayer: frame % 2, reds: min(15, options.reds))
            driver.syncWorldFromState()               // a rack with the requested red count
        case 1:
            driver.load(generatedPositions(count: 1, reds: min(15, options.reds),
                                           seed: options.seed &+ UInt64(frame) &* 7919)[0])
        default:
            var state = GameState(playerNames: ["A", "B"], redCount: min(15, options.reds))
            let spots: [(BallColor, Vec2)] = [(.yellow, Table.yellowSpot), (.green, Table.greenSpot),
                                              (.brown, Table.brownSpot), (.blue, Table.blueSpot),
                                              (.pink, Table.pinkSpot), (.black, Table.blackSpot)]
            var onTable: Set<Int> = [BallID.cue]
            for (colour, spot) in spots {
                guard let id = BallID.colourID(colour) else { continue }
                onTable.insert(id)
                state.ballPositions[id] = spot
            }
            state.ballsOnTable = onTable
            state.ballPositions[BallID.cue] = Vec2(Table.baulkLineX - 200, Table.centreY)
            state.redsRemaining = 0
            state.ballOn = .colourOfSequence(.yellow)
            state.cueBallInHand = false
            state.pending = nil
            driver.load(state)
        }
    }

    /// A focused position for a drill: a legal match-like layout with one target ball in a pocket's
    /// throat or on a jaw and a clear cue-ball line back to it. Only the target is moved into the throat;
    /// every other ball remains somewhere valid on the cloth. The target cycles through all six pockets
    /// and three across-the-mouth positions.
    @discardableResult
    static func loadAThroatStart(of frame: Int, into driver: FrameDriver, options: Options) -> Int {
        let pockets = PocketID.allCases
        let pocket = pockets[frame % pockets.count]
        let start = aMatchDrillStart(
            seed: options.seed &+ UInt64(frame) &* 104_729,
            maxReds: options.reds, frame: frame, throatPocket: pocket)
        driver.load(start.state)
        return start.target
    }

    /// A random legal match position with a variable number of balls. The count ranges from the black
    /// alone to a full fifteen-red layout: mid-frame positions keep all six colours and a random number
    /// of reds, while endgame positions retain the current colour and every colour after it. The teacher
    /// selects the target and pocket, and the caller retains only positions where that pot is verified.
    static func loadARandomMatchStart(of frame: Int, into driver: FrameDriver, options: Options) {
        let start = aMatchDrillStart(
            seed: options.seed &+ UInt64(frame) &* 104_729,
            maxReds: options.reds, frame: frame, throatPocket: nil)
        driver.load(start.state)
    }

    /// One match-like starting layout for either half of the drill set. `throatPocket` pins only the
    /// selected target ball into that pocket; every other ball is placed at random and kept clear of the
    /// target and of the direct cue-ball path to it.
    private static func aMatchDrillStart(
        seed: UInt64, maxReds: Int, frame: Int, throatPocket: PocketID?
    ) -> (state: GameState, target: Int) {
        var random = SeededRandom(seed: seed)
        let maximumReds = max(1, min(15, maxReds))
        let endgame = random.chance(0.25)
        let reds = endgame ? 0 : 1 + random.index(maximumReds)
        let colours = BallColor.coloursInAscendingOrder
        let colourStart = endgame ? random.index(colours.count) : 0
        let ballOnColour = colours[colourStart]
        var onTable: Set<Int> = [BallID.cue]
        var possibleTargets: [Int] = []
        if reds > 0 {
            for offset in 0..<reds {
                let id = BallID.firstRed + offset
                onTable.insert(id)
                possibleTargets.append(id)
            }
        }
        for colour in colours[min(colourStart, colours.count - 1)...] {
            guard let id = BallID.colourID(colour) else { continue }
            onTable.insert(id)
            if reds == 0 { possibleTargets.append(id) }
        }
        let target = possibleTargets[random.index(possibleTargets.count)]

        var state = GameState(playerNames: ["A", "B"], redCount: reds)
        state.ballsOnTable = onTable
        state.ballPositions = [:]
        state.redsRemaining = reds
        state.ballOn = reds > 0 ? .red : .colourOfSequence(ballOnColour)
        state.currentPlayer = frame % 2
        state.cueBallInHand = false
        state.pending = nil
        state.frameOver = false
        state.winner = nil
        state.scores = [0, 0]
        state.breakScore = 0

        var positions: [Int: Vec2] = [:]
        var occupied: [Vec2] = []
        let margin = Table.ballRadius + 1
        func randomPoint() -> Vec2 {
            Vec2(margin + random.unit() * (Table.length - 2 * margin),
                 margin + random.unit() * (Table.width - 2 * margin))
        }
        func distance(from point: Vec2, toSegment a: Vec2, _ b: Vec2) -> Double {
            let ab = b - a
            let lengthSquared = ab.dot(ab)
            guard lengthSquared > 1e-9 else { return point.distance(to: a) }
            let t = min(1, max(0, (point - a).dot(ab) / lengthSquared))
            return point.distance(to: a + ab * t)
        }
        func isClearOfPocketMouths(_ point: Vec2) -> Bool {
            PocketID.allCases.allSatisfy {
                point.distance(to: $0.cut.mouth) > $0.mouth / 2 + Table.ballRadius + 2
            }
        }
        func place(_ id: Int, keepingClearOf line: (Vec2, Vec2)? = nil) -> Bool {
            for _ in 0..<800 {
                let point = randomPoint()
                guard isClearOfPocketMouths(point) else { continue }
                if occupied.contains(where: { $0.distance(to: point) < Table.ballDiameter + 2 }) {
                    continue
                }
                if let line,
                   distance(from: point, toSegment: line.0, line.1) < Table.ballDiameter + 4 {
                    continue
                }
                positions[id] = point
                occupied.append(point)
                return true
            }
            return false
        }

        if let pocket = throatPocket {
            let cut = pocket.cut
            let across = [-0.55, 0.0, 0.55][(frame / PocketID.allCases.count) % 3]
            let targetPoint = cut.mouth + cut.axis * 12
                + cut.axis.perpendicular * (across * cut.width / 2)
            let side = (frame / (PocketID.allCases.count * 3)) % 2 == 0 ? 1.0 : -1.0
            let rawCue = cut.mouth - cut.axis * 700
                + cut.axis.perpendicular * (side * 220)
            let cueMargin = Table.ballRadius + 80
            let cuePoint = Vec2(
                min(max(rawCue.x, cueMargin), Table.length - cueMargin),
                min(max(rawCue.y, cueMargin), Table.width - cueMargin))
            positions[target] = targetPoint
            positions[BallID.cue] = cuePoint
            occupied = [targetPoint, cuePoint]
            let clearLine = (cuePoint, targetPoint)
            for id in onTable.sorted() where id != target && id != BallID.cue {
                _ = place(id, keepingClearOf: clearLine)
            }
        } else {
            _ = place(target)
            _ = place(BallID.cue)
            for id in onTable.sorted() where id != target && id != BallID.cue {
                _ = place(id)
            }
        }
        state.ballPositions = positions
        return (state, target)
    }

    /// `SNOOKERPA2`: count, stride; for every decision the 400 inputs, the action class, the stroke's six
    /// labels, the placement cell and the colour, then the four outcomes.
    static func writeAllPolicySamples(_ samples: [AllPolicySample], to path: String) -> Bool {
        var data = Data()
        data.append(contentsOf: Array("SNOOKERPA2".utf8))
        func put(_ value: UInt32) {
            withUnsafeBytes(of: value.littleEndian) { data.append(contentsOf: $0) }
        }
        func put(_ value: Float) {
            withUnsafeBytes(of: value.bitPattern.littleEndian) { data.append(contentsOf: $0) }
        }
        put(UInt32(samples.count))
        put(UInt32(PolicySituation.count + 1 + 6 + 1 + 1 + 5))
        for sample in samples {
            for value in sample.inputs { put(value) }
            put(sample.action)
            for value in sample.shot { put(value) }
            put(sample.placement)
            put(sample.colour)
            for value in [sample.points, sample.foul, sample.kept, sample.won,
                          sample.highestBreak] {
                put(value)
            }
        }
        do {
            try data.write(to: URL(fileURLWithPath: path))
            return true
        } catch {
            print("could not write \(path): \(error)")
            return false
        }
    }

    /// **Supervised**, every decision: the Hard player's own choices — shots, placements, colours, free
    /// balls and the answers after a foul — at the positions it made them in.
    static func exportEverything(path: String, options: Options) -> Int32 {
        let start = Date()
        var samples: [AllPolicySample] = []
        for frame in 0..<options.frames {
            let driver = FrameDriver(playerNames: ["A", "B"])
            driver.game.decideTheDraw = { frame % 2 }
            loadTheStart(of: frame, into: driver, options: options)
            let teachers = [ComputerPlayer(playerIndex: 0, difficulty: options.difficulty),
                            ComputerPlayer(playerIndex: 1, difficulty: options.difficulty)]
            for teacher in teachers {
                teacher.aimError = 0
                teacher.decideTheDraw = { frame % 2 }
                if options.aimSweep { teacher.aimAdjustments = [-15, -7, -3, 3, 7, 15].map { degrees in degrees * Double.pi / 180 } }
            }
            var frameSamples: [(index: Int, who: Int)] = []
            var highestBreak = [0, 0]
            var decisions = 0
            while !driver.game.state.frameOver, decisions < 800 {
                let who = driver.game.state.currentPlayer
                let situation = teachers[who].policySituation(for: driver)
                let action = teachers[who].nextAction(for: driver)
                guard let label = policyAction(action) else {
                    if options.verbose { print("  stopped: the teacher could not decide") }
                    break
                }
                samples.append(AllPolicySample(inputs: situation.values, action: Float(label.kind),
                                               shot: label.shot,
                                               placement: Float(label.placement),
                                               colour: Float(label.colour)))
                frameSamples.append((samples.count - 1, who))
                decisions += 1
                guard ComputerMatch.apply(action, to: driver) else {
                    if options.verbose { print("  stopped: \(action) was refused") }
                    break
                }
                if case .shoot = action, let index = frameSamples.last?.index {
                    samples[index].points = Float(driver.lastResult?.pointsScored ?? 0)
                    samples[index].foul = driver.lastResult?.foul != nil ? 1 : 0
                    samples[index].kept = driver.game.state.currentPlayer == who ? 1 : 0
                    highestBreak[who] = max(highestBreak[who], driver.game.state.breakScore)
                }
            }
            if let winner = driver.game.state.winner {
                for sample in frameSamples where sample.who == winner { samples[sample.index].won = 1 }
            }
            for sample in frameSamples {
                samples[sample.index].highestBreak = Float(highestBreak[sample.who])
            }
            if options.verbose {
                print("  frame \(frame + 1) of \(options.frames): \(decisions) decisions,"
                        + " \(driver.game.state.scores[0])–\(driver.game.state.scores[1]),"
                        + " \(samples.count) samples, \(String(format: "%.0f", Date().timeIntervalSince(start))) s")
            }
        }
        guard writeAllPolicySamples(samples, to: path) else { return 1 }
        print("wrote \(samples.count) all-decision samples to \(path)")
        return 0
    }

    // MARK: - PPO against Exact

    /// One on-policy Shooter transition. The Decider chooses whether to shoot and Model chooses the
    /// geometry/target; the Shooter's five continuous controls are the PPO action. Old means are recorded
    /// so the probability of the sampled action can be reconstructed after the actor changes.
    struct PPOSampleRow {
        var inputs: [Float]
        var oldMeans: [Float]
        var actions: [Float]
        var reward: Float
        var done: Float
        var won: Float
    }

    /// One variable-size Model transition. Every candidate the geometry offered is retained because the
    /// categorical probability denominator has to be recomputed against the updated Model.
    struct PPOModelSampleRow {
        var candidateInputs: [[Float]]
        var oldScores: [Float]
        var selectedIndex: Int
        var oldTargetMeans: [Float]
        var targetActions: [Float]
        var reward: Float
        var done: Float
        var won: Float
    }

    /// `SNOOKERPS2`: count, stride; the Shooter input, five old means, five sampled controls, and the
    /// step reward, terminal flag and terminal win flag.
    static func writePPOSamples(_ samples: [PPOSampleRow], to path: String) -> Bool {
        var data = Data()
        data.append(contentsOf: Array("SNOOKERPS2".utf8))
        func put(_ value: UInt32) {
            withUnsafeBytes(of: value.littleEndian) { data.append(contentsOf: $0) }
        }
        func put(_ value: Float) {
            withUnsafeBytes(of: value.bitPattern.littleEndian) { data.append(contentsOf: $0) }
        }
        put(UInt32(samples.count))
        put(UInt32(PolicySituation.candidateCount + 2 + 5 + 5 + 3))
        for sample in samples {
            for value in sample.inputs { put(value) }
            for value in sample.oldMeans { put(value) }
            for value in sample.actions { put(value) }
            put(sample.reward)
            put(sample.done)
            put(sample.won)
        }
        do {
            try data.write(to: URL(fileURLWithPath: path))
            return true
        } catch {
            print("could not write \(path): \(error)")
            return false
        }
    }

    /// `SNOOKERPM2`: count, then one variable-size Model row per shot. A Model row has the candidate
    /// count and selected index, the two target means/actions, outcomes, every candidate input, and every
    /// old candidate score.
    static func writePPOModelSamples(_ samples: [PPOModelSampleRow], to path: String) -> Bool {
        var data = Data()
        data.append(contentsOf: Array("SNOOKERPM2".utf8))
        func put(_ value: UInt32) {
            withUnsafeBytes(of: value.littleEndian) { data.append(contentsOf: $0) }
        }
        func put(_ value: Float) {
            withUnsafeBytes(of: value.bitPattern.littleEndian) { data.append(contentsOf: $0) }
        }
        put(UInt32(samples.count))
        for sample in samples {
            put(UInt32(sample.candidateInputs.count))
            put(UInt32(sample.selectedIndex))
            for value in sample.oldTargetMeans { put(value) }
            for value in sample.targetActions { put(value) }
            put(sample.reward)
            put(sample.done)
            put(sample.won)
            for candidate in sample.candidateInputs {
                for value in candidate { put(value) }
            }
            for value in sample.oldScores { put(value) }
        }
        do {
            try data.write(to: URL(fileURLWithPath: path))
            return true
        } catch {
            print("could not write \(path): \(error)")
            return false
        }
    }

    static func ppoModelPath(for shooterPath: String) -> String {
        shooterPath.hasSuffix(".bin")
            ? String(shooterPath.dropLast(4)) + "-model.bin" : shooterPath + "-model.bin"
    }

    /// Collects the learner Model and Shooter on-policy trajectories against the **Exact** player. The
    /// Decider handles turn-taking; Model samples a candidate and cue-ball target; Shooter samples the
    /// stroke for that request. Exact is the environment's opponent, not a label.
    static func exportPPO(path: String, options: Options) -> Int32 {
        guard let deciderPath = options.deciderPath else {
            print("--ai-export-ppo needs --decider <the current all-decisions model>")
            return 2
        }
        guard let decision = LearnedPolicy.loadEverything(path: deciderPath, describe: false) else {
            print("could not load the PPO Decider at \(deciderPath)")
            return 2
        }
        guard let modelPath = options.candidatePolicyPath, let shooterPath = options.shooterPath else {
            print("--ai-export-ppo needs loadable --candidate-policy and --shooter models")
            return 2
        }
        let started = Date()
        var samples: [PPOSampleRow] = []
        var modelSamples: [PPOModelSampleRow] = []
        var learnerWins = 0, exactWins = 0, unfinished = 0
        let modelTemperature = 2.0
        let targetSigma = 0.5
        let aimSigma = 0.5 * Double.pi / 180
        let powerSigma = 0.4
        let spinSigma = 0.25
        let liftSigma = 0.4
        for frame in 0..<options.frames {
            let driver = FrameDriver(playerNames: ["A", "B"])
            let learnerSeat = frame % 2
            let exactSeat = 1 - learnerSeat
            driver.game.decideTheDraw = { learnerSeat }
            loadTheStart(of: frame, into: driver, options: options)
            var random = SeededRandom(seed: options.seed &+ UInt64(frame) &* 104_729)
            let unit: () -> Double = { random.unit() }
            var spareNormal: Double?
            let normal: () -> Double = {
                if let spare = spareNormal {
                    spareNormal = nil
                    return spare
                }
                let first = max(1e-12, unit())
                let second = unit()
                let radius = sqrt(-2 * log(first))
                let angle = 2 * Double.pi * second
                spareNormal = radius * sin(angle)
                return radius * cos(angle)
            }
            guard let sampledShooter = LearnedPolicy.loadShooterSampled(
                path: shooterPath, aimSigma: aimSigma, powerSigma: powerSigma,
                spinSigma: spinSigma, liftSigma: liftSigma, normal: normal
            ) else {
                print("could not load the PPO Shooter at \(shooterPath)")
                return 2
            }
            guard let sampledModel = LearnedPolicy.loadShooterTargetSampled(
                path: modelPath, temperature: modelTemperature, targetSigma: targetSigma,
                uniform: unit, normal: normal
            ) else {
                print("could not load the PPO Model at \(modelPath)")
                return 2
            }

            var pending: LearnedPolicy.PPOShotSample?
            var pendingModel: LearnedPolicy.PPOModelSample?
            let learner = ComputerPlayer(playerIndex: learnerSeat, difficulty: .exact)
            learner.decideEverything = decision
            learner.shotTargetPolicy = { situation, candidates in
                pendingModel = sampledModel(situation, candidates)
                return pendingModel?.request
            }
            learner.shooterPolicy = { situation, request in
                pending = sampledShooter(situation, request)
                return pending?.shot
            }
            learner.aimError = options.selfPlayAimError
            learner.aimErrorSource = unit
            learner.decideTheDraw = { learnerSeat }

            let exact = ComputerPlayer(playerIndex: exactSeat, difficulty: .exact)
            exact.aimError = 0
            exact.decideTheDraw = { learnerSeat }

            var latestRow: Int?
            var decisions = 0
            var shots = 0
            while !driver.game.state.frameOver, decisions < 900 {
                let who = driver.game.state.currentPlayer
                let before = driver.game.state.scores
                if who == learnerSeat {
                    pending = nil
                    pendingModel = nil
                    let action = learner.nextAction(for: driver)
                    let applied = ComputerMatch.apply(action, to: driver)
                    if case .shoot = action, let chosen = pending, let modelChoice = pendingModel {
                        let after = driver.game.state.scores
                        let swing = (after[learnerSeat] - before[learnerSeat])
                            - (after[exactSeat] - before[exactSeat])
                        var positional = 0.0
                        let targetBall: Int?
                        if case .pot(let ball, _, _) = modelChoice.request.candidate.intent {
                            targetBall = ball
                        } else {
                            targetBall = nil
                        }
                        let potted = targetBall.map {
                            driver.lastStroke?.potted.contains($0) ?? false
                        } ?? false
                        if potted {
                            let target = modelChoice.request.cueBallTarget
                            let error = driver.game.state.ballPositions[BallID.cue]?
                                .distance(to: target) ?? 4000
                            positional += 0.5 + 1.5 * (1 - min(1, error / 1500))
                        }
                        if driver.lastResult?.foul != nil { positional -= 0.75 }
                        if driver.lastStroke?.cueBallPotted == true { positional -= 1.0 }
                        if driver.game.state.currentPlayer == learnerSeat {
                            positional += 0.5 * min(1, learner.opportunity(in: driver.game.state))
                        }
                        let reward = Float(Double(swing) / 10.0 + positional)
                        samples.append(PPOSampleRow(
                            inputs: chosen.inputs, oldMeans: chosen.oldMeans,
                            actions: chosen.actions,
                            reward: reward, done: 0, won: 0))
                        modelSamples.append(PPOModelSampleRow(
                            candidateInputs: modelChoice.candidateInputs,
                            oldScores: modelChoice.oldScores,
                            selectedIndex: modelChoice.selectedIndex,
                            oldTargetMeans: modelChoice.oldTargetMeans,
                            targetActions: modelChoice.targetActions,
                            reward: reward, done: 0, won: 0))
                        latestRow = samples.count - 1
                        shots += 1
                    }
                    guard applied else {
                        if let latestRow {
                            samples[latestRow].done = 1
                            modelSamples[latestRow].done = 1
                        }
                        break
                    }
                } else {
                    let action = exact.nextAction(for: driver)
                    let applied = ComputerMatch.apply(action, to: driver)
                    let after = driver.game.state.scores
                    if let latestRow {
                        let swing = (after[learnerSeat] - before[learnerSeat])
                            - (after[exactSeat] - before[exactSeat])
                        let reward = Float(Double(swing) / 10.0)
                        samples[latestRow].reward += reward
                        modelSamples[latestRow].reward += reward
                    }
                    guard applied else { break }
                }
                decisions += 1
            }

            let winner = driver.game.state.winner
            if let latestRow {
                samples[latestRow].done = 1
                modelSamples[latestRow].done = 1
                if winner == learnerSeat {
                    samples[latestRow].reward += 1
                    samples[latestRow].won = 1
                    modelSamples[latestRow].reward += 1
                    modelSamples[latestRow].won = 1
                } else if winner == exactSeat {
                    samples[latestRow].reward -= 1
                    modelSamples[latestRow].reward -= 1
                }
            }
            if winner == learnerSeat {
                learnerWins += 1
            } else if winner == exactSeat {
                exactWins += 1
            } else {
                unfinished += 1
                if let latestRow {
                    samples[latestRow].done = 0
                    modelSamples[latestRow].done = 0
                }
            }
            if options.verbose {
                let scores = driver.game.state.scores
                print("  PPO frame \(frame + 1) of \(options.frames): Exact in seat "
                      + "\(exactSeat == 0 ? "A" : "B"), \(scores[0])–\(scores[1]), "
                      + "\(winner == learnerSeat ? "learner" : winner == exactSeat ? "Exact" : "unfinished"), "
                      + "\(shots) learner shots, \(samples.count) transitions, "
                      + "\(String(format: "%.0f", Date().timeIntervalSince(started))) s")
            }
        }
        guard writePPOSamples(samples, to: path) else { return 1 }
        let modelPathOut = ppoModelPath(for: path)
        guard writePPOModelSamples(modelSamples, to: modelPathOut) else { return 1 }
        print("wrote \(samples.count) on-policy Model+Shooter transitions to \(path) and "
              + "\(modelPathOut); "
              + "learner \(learnerWins), Exact \(exactWins), unfinished \(unfinished)")
        return samples.isEmpty ? 1 : 0
    }

    /// Collect Shooter-only PPO transitions from fixed potting drills. The Decider is not consulted at all;
    /// the Model supplies a configurable share of the geometry/target requests and is otherwise frozen in the
    /// background, with the drill's Exact proposal fixing the request. Every drill is one physical stroke and
    /// one complete transition, which removes the opponent and administrative turns of a whole frame.
    static func exportPPODrills(path: String, options: Options) -> Int32 {
        guard let drillPath = options.ppoDrillPath else {
            print("--ai-export-ppo-drills needs --ppo-drills <drill file>")
            return 2
        }
        guard let modelPath = options.candidatePolicyPath, let shooterPath = options.shooterPath else {
            print("--ai-export-ppo-drills needs --candidate-policy and --shooter")
            return 2
        }
        let drills: AccuracyDrillFile
        do {
            let data = try Data(contentsOf: URL(fileURLWithPath: drillPath))
            drills = try JSONDecoder().decode(AccuracyDrillFile.self, from: data)
        } catch {
            print("could not read PPO drills from \(drillPath): \(error)")
            return 2
        }
        guard !drills.drills.isEmpty else {
            print("the PPO drill file has no shots")
            return 2
        }

        var random = SeededRandom(seed: options.seed)
        let unit: () -> Double = { random.unit() }
        var spareNormal: Double?
        let normal: () -> Double = {
            if let spare = spareNormal {
                spareNormal = nil
                return spare
            }
            let first = max(1e-12, unit())
            let second = unit()
            let radius = sqrt(-2 * log(first))
            let angle = 2 * Double.pi * second
            spareNormal = radius * sin(angle)
            return radius * cos(angle)
        }
        guard let sampledShooter = LearnedPolicy.loadShooterSampled(
            path: shooterPath, aimSigma: 0.5 * Double.pi / 180, powerSigma: 0.4,
            spinSigma: 0.25, liftSigma: 0.4, normal: normal
        ), let sampledModel = LearnedPolicy.loadShooterTargetSampled(
            path: modelPath, temperature: 2, targetSigma: 0.5, uniform: unit, normal: normal
        ) else {
            print("could not load the frozen Model or Shooter for the drill rollout")
            return 2
        }

        let started = Date()
        var samples: [PPOSampleRow] = []
        var exactRequests = 0, modelRequests = 0, skipped = 0, targetPots = 0
        for passIndex in 0..<options.drillRepeats {
            for (index, drill) in drills.drills.enumerated() {
                let driver = FrameDriver(playerNames: ["A", "B"])
                driver.game.decideTheDraw = { 0 }
                driver.load(state(from: drill))
                let player = ComputerPlayer(playerIndex: 0, difficulty: .exact)
                player.aimError = options.selfPlayAimError
                player.aimErrorSource = unit

                let useModel = unit() < options.ppoDrillModelShare
                var request: Shooter.Request?
                var sampled: LearnedPolicy.PPOShotSample?
                player.shotTargetPolicy = { situation, candidates in
                    if useModel {
                        modelRequests += 1
                        request = sampledModel(situation, candidates)?.request
                        return request
                    }
                    guard let target = drill.cueBallTarget,
                          let pocket = PocketID(rawValue: drill.targetPocket) else { return nil }
                    let matches = candidates.filter {
                        guard case .pot(let ball, let candidatePocket, _) = $0.intent else { return false }
                        return ball == drill.targetBall && candidatePocket == pocket
                    }
                    guard let candidate = matches.min(by: {
                        ShotGeometry.angleBetween($0.shot.angle, drill.teacherShot.angle)
                            < ShotGeometry.angleBetween($1.shot.angle, drill.teacherShot.angle)
                    }) else { return nil }
                    exactRequests += 1
                    request = Shooter.Request(candidate: candidate,
                                              cueBallTarget: Vec2(target.x, target.y))
                    return request
                }
                player.shooterPolicy = { situation, shotRequest in
                    sampled = sampledShooter(situation, shotRequest)
                    return sampled?.shot
                }

                let action = player.nextAction(for: driver)
                guard case .shoot = action, let chosen = sampled, let chosenRequest = request,
                      ComputerMatch.apply(action, to: driver) else {
                    skipped += 1
                    continue
                }

                let targetBall: Int?
                if case .pot(let ball, _, _) = chosenRequest.candidate.intent {
                    targetBall = ball
                } else {
                    targetBall = nil
                }
                let potted = targetBall.map {
                    driver.lastStroke?.potted.contains($0) ?? false
                } ?? false
                let firstContact = targetBall.map {
                    driver.lastStroke?.firstContacts == [$0]
                } ?? false
                let foul = driver.lastResult?.foul != nil
                let cuePotted = driver.lastStroke?.cueBallPotted == true
                let points = driver.lastResult?.pointsScored ?? 0

                // A one-shot drill is its own episode. The reward keeps the same shape as the full-frame
                // environment: the shot's points, the value of carrying out the requested position, and
                // explicit charges for a miss, a foul and the cue ball going down.
                var reward = Double(points) / 10
                if potted {
                    let error = driver.game.state.ballPositions[BallID.cue]?
                        .distance(to: chosenRequest.cueBallTarget) ?? 4000
                    reward += 0.5 + 1.5 * (1 - min(1, error / 1500))
                    if firstContact { reward += 0.15 }
                } else {
                    reward -= 0.25
                }
                if foul { reward -= 0.75 }
                if cuePotted { reward -= 1 }

                samples.append(PPOSampleRow(
                    inputs: chosen.inputs, oldMeans: chosen.oldMeans, actions: chosen.actions,
                    reward: Float(reward), done: 1, won: potted ? 1 : 0))
                if potted { targetPots += 1 }
                if options.verbose, (index + 1) % 40 == 0 {
                    print("  drill \(passIndex + 1).\(index + 1): \(samples.count) transitions, "
                          + "\(targetPots) target pots, "
                          + "\(String(format: "%.0f", Date().timeIntervalSince(started))) s")
                }
            }
        }
        guard writePPOSamples(samples, to: path) else { return 1 }
        print("wrote \(samples.count) Shooter drill transitions to \(path); "
              + "\(exactRequests) Exact requests, \(modelRequests) Model requests, "
              + "\(targetPots) target pots, \(skipped) skipped; Decider and Model are frozen")
        return samples.isEmpty ? 1 : 0
    }

    /// **Self-play**, every decision: the network plays itself and the Hard player labels each position the
    /// network actually visits, including the administrative ones.
    static func selfPlayEverything(path: String, options: Options) -> Int32 {
        guard let policyPath = options.policyPath,
              let decision = LearnedPolicy.loadEverything(path: policyPath) else {
            print("--ai-selfplay-all needs --policy <an all-decisions model that loads>")
            return 2
        }
        let start = Date()
        var samples: [AllPolicySample] = []
        for frame in 0..<options.frames {
            let driver = FrameDriver(playerNames: ["A", "B"])
            driver.game.decideTheDraw = { frame % 2 }
            loadTheStart(of: frame, into: driver, options: options)
            let learners = [ComputerPlayer(playerIndex: 0, difficulty: .hard),
                            ComputerPlayer(playerIndex: 1, difficulty: .hard)]
            let teachers = [ComputerPlayer(playerIndex: 0, difficulty: .hard),
                            ComputerPlayer(playerIndex: 1, difficulty: .hard)]
            for player in learners {
                player.decideEverything = decision
                player.aimError = options.selfPlayAimError
                player.decideTheDraw = { frame % 2 }
            }
            for teacher in teachers {
                teacher.aimError = 0
                teacher.decideTheDraw = { frame % 2 }
                if options.aimSweep { teacher.aimAdjustments = [-15, -7, -3, 3, 7, 15].map { degrees in degrees * Double.pi / 180 } }
            }
            var frameSamples: [(index: Int, who: Int)] = []
            var decisions = 0
            while !driver.game.state.frameOver, decisions < 800 {
                let who = driver.game.state.currentPlayer
                let situation = teachers[who].policySituation(for: driver)
                let action = learners[who].nextAction(for: driver)
                if let label = policyAction(teachers[who].nextAction(for: driver)) {
                    samples.append(AllPolicySample(inputs: situation.values,
                                                   action: Float(label.kind), shot: label.shot,
                                                   placement: Float(label.placement),
                                                   colour: Float(label.colour)))
                    frameSamples.append((samples.count - 1, who))
                }
                decisions += 1
                guard ComputerMatch.apply(action, to: driver) else { break }
                if case .shoot = action, let index = frameSamples.last?.index {
                    samples[index].points = Float(driver.lastResult?.pointsScored ?? 0)
                    samples[index].foul = driver.lastResult?.foul != nil ? 1 : 0
                    samples[index].kept = driver.game.state.currentPlayer == who ? 1 : 0
                }
            }
            if let winner = driver.game.state.winner {
                for sample in frameSamples where sample.who == winner { samples[sample.index].won = 1 }
            }
            if options.verbose {
                print("  frame \(frame + 1) of \(options.frames): \(decisions) decisions,"
                        + " \(driver.game.state.scores[0])–\(driver.game.state.scores[1]),"
                        + " \(samples.count) samples, \(String(format: "%.0f", Date().timeIntervalSince(start))) s")
            }
        }
        guard writeAllPolicySamples(samples, to: path) else { return 1 }
        print("wrote \(samples.count) self-play all-decision samples to \(path)")
        return 0
    }

    /// The **network playing itself**, with no teacher, recording its own decisions and — the only label a
    /// self-play round is allowed to learn from — **which side won the frame**. The losers' decisions stay
    /// in the file so the training can weigh them down; nothing here is scored by a pot.
    static func selfPlayWins(path: String, options: Options) -> Int32 {
        guard let deciderPath = options.deciderPath,
              let decision = LearnedPolicy.loadEverything(path: deciderPath, describe: false) else {
            print("--ai-selfplay-wins needs --decider <a decision model that loads>")
            return 2
        }
        let shotModels = loadShotModels(options.candidatePolicyPath,
                                        shooterPath: options.shooterPath, describe: false)
        let start = Date()
        print(String(format: "self-play cue action: σ %.2f° of aim error on every shot",
                     options.selfPlayAimErrorDegrees))
        var samples: [AllPolicySample] = []
        var candidateSamples: [CandidateSample] = []
        var wins = [0, 0]
        var bestBreak = [0, 0]
        var frameReports: [[String: Any]] = []
        var totalDecisions = 0
        var unfinished = 0
        for frame in 0..<options.frames {
            let driver = FrameDriver(playerNames: ["A", "B"])
            driver.game.decideTheDraw = { frame % 2 }
            loadTheStart(of: frame, into: driver, options: options)
            // The cue action's own randomness is seeded too, so the same seed really is the same match
            // and an evolution generation compares its individuals on the same misses as well as the
            // same layouts.
            var random = SeededRandom(seed: options.seed &+ UInt64(frame) &* 104_729)
            let unit: () -> Double = { random.unit() }
            let players = (0...1).map { seat -> ComputerPlayer in
                let player = ComputerPlayer(playerIndex: seat, difficulty: options.difficulty)
                player.decideEverything = decision
                player.shotTargetPolicy = shotModels.target
                player.shooterPolicy = shotModels.shooter
                player.shotPolicy = shotModels.legacy
                player.aimError = options.selfPlayAimError
                player.aimErrorSource = unit
                player.decideTheDraw = { frame % 2 }
                return player
            }
            var frameSamples: [(index: Int, who: Int)] = []
            var frameCandidates: [(index: Int, who: Int)] = []
            var highestBreak = [0, 0]
            var decisions = 0
            while !driver.game.state.frameOver, decisions < 900 {
                let who = driver.game.state.currentPlayer
                let situation = players[who].policySituation(for: driver)
                let action = players[who].nextAction(for: driver)
                var targetRows: Range<Int>?
                if !options.measureOnly {
                    if let label = policyAction(action) {
                        samples.append(AllPolicySample(inputs: situation.values,
                                                       action: Float(label.kind), shot: label.shot,
                                                       placement: Float(label.placement),
                                                       colour: Float(label.colour)))
                        frameSamples.append((samples.count - 1, who))
                    }
                    if case .shoot(let shot) = action {
                        // The stroke is trained from the same frame: the candidates the geometry offered,
                        // the one the network played, and the stroke it played.
                        let candidates = players[who].policyCandidates(for: driver)
                        if !candidates.isEmpty {
                            var bestIndex = 0
                            var bestCost = Double.greatestFiniteMagnitude
                            for (index, candidate) in candidates.enumerated() {
                                let cost = ShotGeometry.angleBetween(candidate.shot.angle, shot.angle)
                                if cost < bestCost { bestCost = cost; bestIndex = index }
                            }
                            let shotTarget = policyLabels(shot)
                            let first = candidateSamples.count
                            for (index, candidate) in candidates.enumerated() {
                                candidateSamples.append(CandidateSample(
                                    inputs: situation.candidateValues(candidate),
                                    label: index == bestIndex ? 1 : 0,
                                    target: [0, 0], shot: shotTarget))
                                frameCandidates.append((candidateSamples.count - 1, who))
                            }
                            targetRows = first..<candidateSamples.count
                        }
                    }
                }
                decisions += 1
                let applied = ComputerMatch.apply(action, to: driver)
                if applied, case .shoot = action, let targetRows {
                    let cue = driver.game.state.ballPositions[BallID.cue]
                        ?? Vec2(Table.length / 2, Table.centreY)
                    let target = [Float(cue.x / Table.length), Float(cue.y / Table.width)]
                    for index in targetRows { candidateSamples[index].target = target }
                }
                guard applied else { break }
                if case .shoot = action, let index = frameSamples.last?.index {
                    samples[index].points = Float(driver.lastResult?.pointsScored ?? 0)
                    samples[index].foul = driver.lastResult?.foul != nil ? 1 : 0
                    samples[index].kept = driver.game.state.currentPlayer == who ? 1 : 0
                    highestBreak[who] = max(highestBreak[who], driver.game.state.breakScore)
                }
            }
            if let winner = driver.game.state.winner {
                wins[winner] += 1
                for sample in frameSamples where sample.who == winner { samples[sample.index].won = 1 }
            }
            let scores = driver.game.state.scores
            let breaks = (0...1).map { driver.game.state.players[$0].highestBreak }
            // The per-frame break comes from the rules' own record, so a measuring run gets it too: the
            // sample-by-sample update below only exists while a dataset is being collected.
            highestBreak[0] = max(highestBreak[0], breaks[0])
            highestBreak[1] = max(highestBreak[1], breaks[1])
            let finished = driver.game.state.frameOver
            if !finished { unfinished += 1 }
            totalDecisions += decisions
            frameReports.append([
                "index": frame + 1,
                "scores": scores,
                "winner": driver.game.state.winner.map { $0 == 0 ? "A" : "B" } ?? NSNull(),
                "breaks": breaks,
                "decisions": decisions,
                "finished": finished,
            ])
            for sample in frameSamples {
                samples[sample.index].highestBreak = Float(highestBreak[sample.who])
            }
            for sample in frameCandidates {
                candidateSamples[sample.index].won =
                    driver.game.state.winner == sample.who ? 1 : 0
                candidateSamples[sample.index].highestBreak = Float(highestBreak[sample.who])
            }
            bestBreak[0] = max(bestBreak[0], highestBreak[0])
            bestBreak[1] = max(bestBreak[1], highestBreak[1])
            print("  frame \(frame + 1) of \(options.frames): \(decisions) decisions,"
                    + " \(driver.game.state.scores[0])–\(driver.game.state.scores[1])"
                    + " \(driver.game.state.winner.map { $0 == 0 ? "A" : "B" } ?? "unfinished"),"
                    + " breaks \(highestBreak[0]) and \(highestBreak[1]),"
                    + " \(samples.count) samples, \(String(format: "%.0f", Date().timeIntervalSince(start))) s")
        }
        if let reportPath = options.reportPath {
            let report: [String: Any] = [
                "mode": "selfplay",
                "model": deciderPath,
                "frames": frameReports,
                "summary": [
                    "frames": options.frames,
                    "wins": wins,
                    "breaks": bestBreak,
                    "decisions": totalDecisions,
                    "unfinished": unfinished,
                    "points": [driverPoints(in: frameReports, side: 0),
                               driverPoints(in: frameReports, side: 1)],
                ],
            ]
            writeReport(report, to: reportPath)
        }
        if options.measureOnly {
            print("measured \(options.frames) frame(s) without writing a dataset")
            return 0
        }
        guard writeAllPolicySamples(samples, to: path) else { return 1 }
        let candidatesPath = path.hasSuffix(".bin")
            ? String(path.dropLast(4)) + "-candidates.bin" : path + "-candidates.bin"
        guard writeCandidateSamples(candidateSamples, to: candidatesPath) else { return 1 }
        let wonSamples = samples.filter { $0.won > 0 }.count
        print("wrote \(samples.count) self-play samples (\(wonSamples) from the frames that were won)"
                + " to \(path); the frames were \(wins[0])–\(wins[1]);"
                + " the highest breaks were \(bestBreak[0]) and \(bestBreak[1])")
        print("wrote \(candidateSamples.count) candidate rows for the stroke to \(candidatesPath)")
        return 0
    }

    /// Two decision models against each other, one on each seat, the seats alternating between frames. What
    /// is reported is **frames won**: the acceptance test for a self-play round.
    static func playMatch(first: String, second: String, options: Options) -> Int32 {
        guard let a = LearnedPolicy.loadEverything(path: first, describe: false),
              let b = LearnedPolicy.loadEverything(path: second, describe: false) else {
            print("--ai-match needs two decision models that load")
            return 2
        }
        let shotModels = loadShotModels(options.candidatePolicyPath,
                                        shooterPath: options.shooterPath, describe: false)
        // Which model is which side of the match, up front: the frame lines and the result use A and B, and
        // a result means nothing without knowing which file was A.
        print("A: \(first)")
        print("B: \(second)")
        print("the seats alternate each frame: A takes seat 0 on even frames, seat 1 on odd ones")
        if let shotPath = options.candidatePolicyPath {
            print("both sides play the stroke from \(shotPath)")
        }
        print(String(format: "self-play cue action: σ %.2f° of aim error on every shot",
                     options.selfPlayAimErrorDegrees))
        var wins = [0, 0]
        var points = [0, 0]
        var highestBreaks = [0, 0]
        var frameReports: [[String: Any]] = []
        var totalDecisions = 0
        var unfinished = 0
        for frame in 0..<options.frames {
            let driver = FrameDriver(playerNames: ["A", "B"])
            driver.game.decideTheDraw = { frame % 2 }
            loadTheStart(of: frame, into: driver, options: options)
            var random = SeededRandom(seed: options.seed &+ UInt64(frame) &* 104_729)
            let unit: () -> Double = { random.unit() }
            // Alternate who breaks, so neither model gets the opening every frame.
            let aSeat = frame % 2
            let models = aSeat == 0 ? [a, b] : [b, a]
            let players = (0...1).map { seat -> ComputerPlayer in
                let player = ComputerPlayer(playerIndex: seat, difficulty: options.difficulty)
                player.aimError = options.selfPlayAimError
                player.aimErrorSource = unit
                player.decideEverything = models[seat]
                player.shotTargetPolicy = shotModels.target
                player.shooterPolicy = shotModels.shooter
                player.shotPolicy = shotModels.legacy
                player.decideTheDraw = { frame % 2 }
                return player
            }
            var decisions = 0
            while !driver.game.state.frameOver, decisions < 900 {
                let who = driver.game.state.currentPlayer
                let action = players[who].nextAction(for: driver)
                decisions += 1
                guard ComputerMatch.apply(action, to: driver) else { break }
            }
            let scores = driver.game.state.scores
            points[0] += aSeat == 0 ? scores[0] : scores[1]
            points[1] += aSeat == 0 ? scores[1] : scores[0]
            if let winner = driver.game.state.winner {
                wins[winner == aSeat ? 0 : 1] += 1
            }
            let scoresAB = aSeat == 0 ? scores : [scores[1], scores[0]]
            let breaksSeat = (0...1).map { driver.game.state.players[$0].highestBreak }
            let breaks = aSeat == 0 ? breaksSeat : [breaksSeat[1], breaksSeat[0]]
            let finished = driver.game.state.frameOver
            if !finished { unfinished += 1 }
            totalDecisions += decisions
            for side in 0...1 { highestBreaks[side] = max(highestBreaks[side], breaks[side]) }
            frameReports.append([
                "index": frame + 1,
                "seatOfA": aSeat,
                "scores": scoresAB,
                "winner": driver.game.state.winner.map { ($0 == aSeat ? "A" : "B") as Any } ?? NSNull(),
                "breaks": breaks,
                "decisions": decisions,
                "finished": finished,
            ])
            print("  frame \(frame + 1): \(scores[0])–\(scores[1]),"
                    + " \(driver.game.state.winner.map { $0 == aSeat ? "A" : "B" } ?? "unfinished")")
        }
        print("frames won  A \(wins[0]) – \(wins[1]) B   (points \(points[0])–\(points[1]))")
        if let reportPath = options.reportPath {
            let report: [String: Any] = [
                "mode": "match",
                "a": first,
                "b": second,
                "frames": frameReports,
                "summary": [
                    "frames": options.frames,
                    "wins": wins,
                    "points": points,
                    "breaks": highestBreaks,
                    "decisions": totalDecisions,
                    "unfinished": unfinished,
                ],
            ]
            writeReport(report, to: reportPath)
            // A report is a measurement: the caller is an evolution loop, where losing is an answer and
            // not a failed command. Without a report the old acceptance semantics stay.
            return 0
        }
        return wins[1] > wins[0] ? 1 : 0
    }

    private struct VersionStack {
        var name: String
        var decider: (PolicySituation) -> ComputerPlayer.Action?
        var target: ((PolicySituation, [ShotCandidate]) -> Shooter.Request?)?
        var shooter: Shooter.Policy?
        var legacy: ((PolicySituation, [ShotCandidate]) -> Shot?)?
    }

    private static func loadVersion(_ path: String) -> VersionStack? {
        let folder = URL(fileURLWithPath: path)
        guard let decider = LearnedPolicy.loadEverything(
            path: folder.appendingPathComponent("Decider.mlmodelc").path, describe: false
        ) else { return nil }
        let model = folder.appendingPathComponent("Model.mlmodelc").path
        let shooter = folder.appendingPathComponent("Shooter.mlmodelc").path
        let models = loadShotModels(model, shooterPath: shooter, describe: false)
        guard models.legacy != nil || (models.target != nil && models.shooter != nil) else {
            return nil
        }
        return VersionStack(name: folder.lastPathComponent, decider: decider,
                            target: models.target, shooter: models.shooter, legacy: models.legacy)
    }

    /// Plays two complete saved stacks against each other. Unlike `--ai-match`, each side keeps its own
    /// Decider, Model and Shooter; the report compares frames won and each version's highest break.
    static func playVersionsMatch(first: String, second: String, options: Options) -> Int32 {
        guard let a = loadVersion(first), let b = loadVersion(second) else {
            print("--ai-match-versions needs two folders containing loadable Decider and shot networks")
            return 2
        }
        print("A: \(a.name)")
        print("B: \(b.name)")
        print(String(format: "aim fluctuation: σ %.3f° on every shot",
                     options.selfPlayAimErrorDegrees))
        var wins = [0, 0], points = [0, 0], breaks = [0, 0]
        var frames: [[String: Any]] = []
        var unfinished = 0
        for index in 0..<options.frames {
            let driver = FrameDriver(playerNames: [a.name, b.name])
            loadTheStart(of: index, into: driver, options: options)
            let aSeat = index % 2
            let stacks = aSeat == 0 ? [a, b] : [b, a]
            var random = SeededRandom(seed: options.seed &+ UInt64(index) &* 104_729)
            let unit: () -> Double = { random.unit() }
            let players = (0...1).map { seat -> ComputerPlayer in
                let stack = stacks[seat]
                let player = ComputerPlayer(playerIndex: seat, difficulty: options.difficulty)
                player.decideEverything = stack.decider
                player.shotTargetPolicy = stack.target
                player.shooterPolicy = stack.shooter
                player.shotPolicy = stack.legacy
                player.aimError = options.selfPlayAimError
                player.aimErrorSource = unit
                player.decideTheDraw = { index % 2 }
                return player
            }
            var decisions = 0
            while !driver.game.state.frameOver, decisions < 900 {
                let who = driver.game.state.currentPlayer
                let action = players[who].nextAction(for: driver)
                decisions += 1
                guard ComputerMatch.apply(action, to: driver) else { break }
            }
            let state = driver.game.state
            let scores = aSeat == 0 ? state.scores : [state.scores[1], state.scores[0]]
            let frameBreaks = (0...1).map { state.players[$0].highestBreak }
            let orderedBreaks = aSeat == 0 ? frameBreaks : [frameBreaks[1], frameBreaks[0]]
            for side in 0...1 {
                points[side] += scores[side]
                breaks[side] = max(breaks[side], orderedBreaks[side])
            }
            let winner = state.winner.map { $0 == aSeat ? "A" : "B" }
            if let winner { wins[winner == "A" ? 0 : 1] += 1 } else { unfinished += 1 }
            frames.append(["index": index + 1, "scores": scores,
                           "breaks": orderedBreaks,
                           "winner": winner as Any? ?? NSNull(),
                           "decisions": decisions, "finished": state.frameOver])
            print("  frame \(index + 1): \(scores[0])–\(scores[1]), "
                  + "\(winner ?? "unfinished"), breaks \(orderedBreaks[0]) and \(orderedBreaks[1])")
        }
        print("versions won  A \(wins[0])–\(wins[1]) B")
        print("highest break A \(breaks[0]), B \(breaks[1])")
        if let reportPath = options.reportPath {
            writeReport([
                "mode": "version-match", "a": a.name, "b": b.name, "frames": frames,
                "summary": ["frames": options.frames, "wins": wins, "breaks": breaks,
                            "points": points, "unfinished": unfinished],
            ], to: reportPath)
            return 0
        }
        return wins[1] > wins[0] ? 1 : 0
    }

    /// The points each side of a self-play report scored, added up over the frames. Both seats are in the
    /// report's own seat order, which is the order the frame lines use.
    private static func driverPoints(in frames: [[String: Any]], side: Int) -> Int {
        frames.reduce(0) { total, frame in
            let scores = frame["scores"] as? [Int] ?? [0, 0]
            return total + (scores.count > side ? scores[side] : 0)
        }
    }

    /// A machine-readable measurement for the studio's evolution loop. Everything the selection needs —
    /// frames, points, highest breaks, whether a frame finished — is in one file, so the loop never has to
    /// read a human log.
    private static func writeReport(_ report: [String: Any], to path: String) {
        do {
            let url = URL(fileURLWithPath: path)
            try FileManager.default.createDirectory(at: url.deletingLastPathComponent(),
                                                    withIntermediateDirectories: true)
            let data = try JSONSerialization.data(withJSONObject: report,
                                                   options: [.prettyPrinted, .sortedKeys])
            try data.write(to: url)
            print("wrote \(path)")
        } catch {
            print("could not write \(path): \(error)")
        }
    }

    // MARK: - What thinking costs

    /// A position as it is written down: what it looks like, what the player's own arithmetic made of it,
    /// what the stroke played from it scored, and which visit it belonged to. The two returns are filled in
    /// when the visit ends, because that is when they are known.
    struct TrainingSample {
        var features: PositionFeatures
        var arithmetic: Double
        var points: Int
        var visit: Int
        /// The points scored from this position until the table passed — what a value function is for.
        var visitReturn = 0.0
        /// The same sum with each stroke worth `discount` of the one before it: truer to how a break is
        /// valued, and a good deal quieter a thing to learn from.
        var discountedReturn = 0.0

        /// The numbers beside the features. The visit is not a target at all — it is there so that a
        /// training run can group a visit's positions together and build its own targets from them.
        static let columns = 5

        var targets: [Float] {
            [Float(visitReturn), Float(points), Float(discountedReturn), Float(arithmetic), Float(visit)]
        }
    }

    /// What each position in a visit was worth, once the visit is over.
    ///
    /// The plain return is the points scored from the position until the table passed. The discounted one
    /// is the same sum with each stroke worth `discount` of the one before it, which is quieter: a position
    /// early in a visit is not really worth the whole of the twenty-point break that followed it, and the
    /// noise of that break's later strokes is exactly what stops a network learning anything from it. The
    /// stroke played from the position itself is the search's business and is not in either sum — the
    /// search adds it separately, which is what makes `points + V(next)` and not `V(here)`.
    static func visitReturns(_ samples: [TrainingSample], discount: Double = 0.7) -> [TrainingSample] {
        var filled = samples
        for index in filled.indices {
            filled[index].visitReturn = Double(filled[index...].reduce(0) { $0 + $1.points })
            var discounted = 0.0
            for later in (index + 1)..<filled.count {
                discounted += pow(discount, Double(later - index - 1)) * Double(filled[later].points)
            }
            filled[index].discountedReturn = discounted
        }
        return filled
    }

    // MARK: - Positions, and the data they make

    /// The options the position-driven modes take.
    struct Options {
        var positions = 200
        var reds = 15
        var seed: UInt64 = 1
        var exploration = 0.25
        var difficulty: ComputerPlayer.Difficulty = .easy
        var verbose = true
        /// Whether to judge positions with a learned value function rather than the built-in arithmetic.
        var learned = false
        var modelPath: String?
        /// Whether the check should fill both seats and play the frame out entire.
        var bothSeats = false
        /// How many of its own shots ahead the computer looks, when the run asks for something other than
        /// the default of three.
        var depth: Int?
        /// Whether the shot's spin and strength are tuned by the line they leave rather than by the
        /// one-shot value: `--line-tuning` on, `--no-line-tuning` off. Nothing means **the difficulty's
        /// own** — on for Hard, off for the others. See `ComputerPlayer.tuneAgainstTheLine`.
        var lineTuning: Bool?
        /// A learned policy to play the stroke with: `--policy <model>`. Every parameter of the shot comes
        /// out of the network; without it the search decides, as before.
        var policyPath: String?
        /// A learned policy that makes **every** decision — the stroke, the placement, the colour, the
        /// free ball and the answers after a foul: `--decider <model>`.
        var deciderPath: String?
        /// The aim fluctuation a **self-play** round plays with, in degrees: `--selfplay-error`. The
        /// default is the 0.03° the self-play data has always used; evolution can ask for another.
        var selfPlayAimErrorDegrees: Double = ComputerOpponent.selfPlayAimError * 180 / Double.pi
        var selfPlayAimError: Double { max(0, selfPlayAimErrorDegrees) * Double.pi / 180 }
        /// Aim error for fixed accuracy drills. Zero measures the shot model cleanly; the drill report
        /// can be repeated with a small value to check robustness.
        var accuracyErrorDegrees: Double = 0
        /// How a newly built accuracy drill file is labelled: a mixed set, or wholly training/validation
        /// when the studio builds two independent files with different seeds.
        var drillSplit = "mixed"
        /// A fixed drill file used by `--ai-export-ppo-drills`.
        var ppoDrillPath: String?
        /// The share of drill samples whose geometry and cue-ball target come from the frozen Model rather
        /// than the Exact teacher's drill. The rest keep the drill's proposed shot and target.
        var ppoDrillModelShare = 0.2
        /// How many passes a Shooter-PPO drill export makes over its fixed drill file.
        var drillRepeats = 1
        /// Build spin-rich drills: each retained shot must use substantial side, vertical or combined
        /// spin, pot the required ball and leave a cue-ball destination.
        var spinRichDrills = false
        /// A learned policy **over the proposed shots**: `--candidate-policy <model>`. The geometry supplies
        /// the candidates; the network ranks them and gives the cue-ball target.
        var candidatePolicyPath: String?
        /// The neural Shooter that turns Model's chosen geometry and target into a stroke:
        /// `--shooter <model>`. When omitted, `Shooter2.mlmodelc` beside the Model is used.
        var shooterPath: String?
        /// Where a headless run writes its machine-readable measurement — frames, points, breaks, decisions.
        /// A match with a report is a measurement, so losing does not make the command fail.
        var reportPath: String?
        /// Whether a self-play round should measure only, without collecting or writing training data. The
        /// evolution loop asks the same frames for their breaks and points, not for another dataset.
        var measureOnly = false
        /// Studio test frames are diagnostics after training. An unfinished or stuck frame should be
        /// reported, but it must not discard the trained models before they can be saved as a version.
        var allowTrouble = false
        /// Whether the teacher's tuning also tries aim offsets, so that swerve shots are labelled with the
        /// line they actually have to be aimed along: `--aim-sweep`.
        var aimSweep = false
        /// Whether exported candidate positions are the focused throat/jaw set rather than whole frames.
        var throatPositions = false
        /// Advanced positional data adds stronger side-spin and combined draw/follow variants likely to
        /// send the cue ball into one or more cushions.
        var positionCushion = false
        /// How many frames `--ai-export-policy` and `--ai-selfplay` should play.
        var frames = 10
        /// How far off the line the computer's cue goes, in degrees. Nothing means **the difficulty's
        /// own**: each of the three has a cue action of its own, and `--ai-error` is only for asking what
        /// a different one would do.
        var aimErrorDegrees: Double?

        /// The cue action the run is played with: what `--ai-error` asked for, or the difficulty's.
        var cueAction: Double {
            aimErrorDegrees.map { $0 * Double.pi / 180 } ?? difficulty.aimError
        }

        /// The same in degrees, for the data.
        var cueActionDegrees: Double { cueAction * 180 / Double.pi }

        /// A range of cue actions to play the dataset out with, in degrees, when the run asked for one:
        /// `--ai-error-range <low> <high>`. One net is then a value function for **any** of three
        /// difficulties rather than one per difficulty, because how good the cue action is is a feature of
        /// the position as far as the network is concerned.
        var aimErrorRange: ClosedRange<Double>?

        /// The depth the **challenger** plays to, when a comparison is between two searches rather than
        /// between two ways of judging a position: `--challenger-depth 3` against the run's own `--depth`.
        var challengerDepth: Int?

        init(_ arguments: [String]) {
            if let value = ComputerOpponent.argument("--positions", in: arguments), let n = Int(value) {
                positions = max(1, n)
            }
            if let value = ComputerOpponent.argument("--reds", in: arguments), let n = Int(value) {
                reds = max(1, min(15, n))
            }
            if let value = ComputerOpponent.argument("--seed", in: arguments), let n = UInt64(value) {
                seed = n
            }
            if let value = ComputerOpponent.argument("--explore", in: arguments), let n = Double(value) {
                exploration = max(0, min(1, n))
            }
            if arguments.contains("--hard") { difficulty = .hard }
            if arguments.contains("--medium") { difficulty = .medium }
            if arguments.contains("--exact") { difficulty = .exact }
            verbose = !arguments.contains("--quiet")
            learned = arguments.contains("--learned")
            modelPath = ComputerOpponent.argument("--model", in: arguments)
            bothSeats = arguments.contains("--both")
            if arguments.contains("--line-tuning") { lineTuning = true }
            if arguments.contains("--no-line-tuning") { lineTuning = false }
            policyPath = ComputerOpponent.argument("--policy", in: arguments)
            deciderPath = ComputerOpponent.argument("--decider", in: arguments)
            candidatePolicyPath = ComputerOpponent.argument("--candidate-policy", in: arguments)
            shooterPath = ComputerOpponent.argument("--shooter", in: arguments)
            reportPath = ComputerOpponent.argument("--report", in: arguments)
            measureOnly = arguments.contains("--measure-only")
            allowTrouble = arguments.contains("--allow-trouble")
            throatPositions = arguments.contains("--throat-positions")
            positionCushion = arguments.contains("--position-cushion")
            if let value = ComputerOpponent.argument("--selfplay-error", in: arguments),
               let degrees = Double(value) {
                selfPlayAimErrorDegrees = max(0, degrees)
            }
            if let value = ComputerOpponent.argument("--accuracy-error", in: arguments),
               let degrees = Double(value) {
                accuracyErrorDegrees = max(0, degrees)
            }
            if let value = ComputerOpponent.argument("--drill-split", in: arguments),
               ["mixed", "train", "validation"].contains(value) {
                drillSplit = value
            }
            ppoDrillPath = ComputerOpponent.argument("--ppo-drills", in: arguments)
            if let value = ComputerOpponent.argument("--ppo-drill-model-share", in: arguments),
               let share = Double(value) {
                ppoDrillModelShare = max(0, min(1, share))
            }
            if let value = ComputerOpponent.argument("--drill-repeats", in: arguments),
               let count = Int(value) {
                drillRepeats = max(1, count)
            }
            spinRichDrills = arguments.contains("--spin-rich-drills")
            aimSweep = arguments.contains("--aim-sweep")
            if let value = ComputerOpponent.argument("--frames", in: arguments), let n = Int(value) {
                frames = max(1, n)
            }
            if let value = ComputerOpponent.argument("--depth", in: arguments), let n = Int(value) {
                depth = max(1, n)
            }
            if let value = ComputerOpponent.argument("--challenger-depth", in: arguments),
               let n = Int(value) {
                challengerDepth = max(1, n)
            }
            if let value = ComputerOpponent.argument("--ai-error", in: arguments),
               let degrees = Double(value) {
                aimErrorDegrees = max(0, degrees)
            }
            if let index = arguments.firstIndex(of: "--ai-error-range"),
               arguments.count > index + 2,
               let low = Double(arguments[index + 1]), let high = Double(arguments[index + 2]) {
                aimErrorRange = min(low, high)...max(low, high)
            }
        }
    }

    /// Puts the run's settings on a player: how far off the line its cue goes, and where the randomness
    /// that decides that comes from — one seeded generator for the whole run, so that a run can be had
    /// again exactly.
    static func dress(_ player: ComputerPlayer, with options: Options, random: @escaping () -> Double) {
        player.aimError = options.cueAction
        player.aimErrorSource = random
        if options.aimSweep {
            player.aimAdjustments = [-15, -7, -3, 3, 7, 15].map { $0 * Double.pi / 180 }
        }
        if let lineTuning = options.lineTuning { player.tuneAgainstTheLine = lineTuning }
        if let depth = options.depth { player.depth = depth }
    }

    /// The learned value function, if the run asked for one: nil when it did not, or when the model will
    /// not load — in which case the player simply goes on judging positions the way it always has.
    static func valueFunction(for options: Options) -> ((PositionFeatures) -> Double)? {
        guard options.learned else { return nil }
        return LearnedValue.load(path: options.modelPath ?? "AI/ValueNet.mlpackage")
    }

    static func argument(_ name: String, in arguments: [String]) -> String? {
        guard let index = arguments.firstIndex(of: name), arguments.count > index + 1 else { return nil }
        let value = arguments[index + 1]
        return value.hasPrefix("--") ? nil : value
    }

    /// Writes positions and what a player scored from them, for a network to be trained on.
    ///
    /// The file is `SNOOKERAI1`, then the number of samples and the width of a sample as little-endian
    /// 32-bit numbers, then the samples themselves as 32-bit floats: the position's features, and the
    /// points the striker went on to score from that position before the table passed. Both ends are
    /// written out by `PositionFeatures`, so the file cannot drift from what the player computes.
    static func export(path: String, options: Options) -> Int32 {
        var random = SeededRandom(seed: options.seed ^ 0x5EED_1234)
        let unit: () -> Double = { random.unit() }
        let starts = generatedPositions(count: options.positions, reds: options.reds,
                                        seed: options.seed)
        var samples: [TrainingSample] = []
        var visits = 0
        var strokes = 0
        var visitNumber = 0
        var trouble = 0
        let start = Date()
        let learned = valueFunction(for: options)

        for (index, position) in starts.enumerated() {
            let driver = FrameDriver(playerNames: ["A", "B"])
            driver.load(position)
            let players = [ComputerPlayer(playerIndex: 0, difficulty: options.difficulty),
                           ComputerPlayer(playerIndex: 1, difficulty: options.difficulty)]
            // The cue action this layout is played by, drawn from the range: the value of a position
            // depends on who is asking, and a dataset with one cue action in it could not teach that.
            let low = options.aimErrorRange?.lowerBound ?? options.cueActionDegrees
            let high = options.aimErrorRange?.upperBound ?? options.cueActionDegrees
            let cueAction = (low + random.unit() * (high - low)) * Double.pi / 180
            for player in players {
                player.exploration = options.exploration
                player.randomUnit = unit
                player.decideTheDraw = { 0 }
                player.valueOfPosition = learned
                player.aimError = cueAction
                player.aimErrorSource = unit
            }

            // The positions the striker played from, held open until their visit ends: the points scored
            // from a position are only known once the visit is over, and the target is built from the
            // whole run of them.
            var open: [TrainingSample] = []
            var striker = position.currentPlayer
            var steps = 0
            while !driver.game.state.frameOver, steps < 200 {
                steps += 1
                let state = driver.game.state
                let player = players[state.currentPlayer]
                let action = player.nextAction(for: driver)
                let recorded = action.isAShot
                    ? TrainingSample(features: PositionFeatures.of(state, aimError: cueAction),
                                     arithmetic: player.positionValue(of: state),
                                     points: 0, visit: visitNumber)
                    : nil
                guard ComputerMatch.apply(action, to: driver) else {
                    if !driver.game.state.frameOver { trouble += 1 }
                    break
                }
                if var sample = recorded {
                    // What the stroke scored is known once it has been played, and a foul scores the
                    // striker nothing — the penalty goes the other way.
                    sample.points = driver.lastResult?.pointsScored ?? 0
                    open.append(sample)
                    strokes += 1
                }
                let now = driver.game.state
                if now.frameOver || now.currentPlayer != striker {
                    samples += visitReturns(open)
                    visits += 1
                    visitNumber += 1
                    open.removeAll()
                    striker = now.currentPlayer
                    if now.frameOver { break }
                }
            }
            if options.verbose, (index + 1) % 25 == 0 {
                print("  ... \(index + 1) of \(starts.count) positions, \(samples.count) samples")
            }
        }

        var data = Data()
        data.append(contentsOf: Array("SNOOKERAI2".utf8))
        func put(_ value: UInt32) {
            withUnsafeBytes(of: value.littleEndian) { data.append(contentsOf: $0) }
        }
        func put(_ value: Float) {
            withUnsafeBytes(of: value.bitPattern.littleEndian) { data.append(contentsOf: $0) }
        }
        put(UInt32(samples.count))
        put(UInt32(PositionFeatures.count + TrainingSample.columns))
        for sample in samples {
            for value in sample.features.values { put(value) }
            for value in sample.targets { put(value) }
        }
        do {
            try data.write(to: URL(fileURLWithPath: path))
        } catch {
            print("could not write \(path): \(error)")
            return 1
        }

        let targets = samples.map(\.visitReturn)
        let mean = targets.isEmpty ? 0 : targets.reduce(0, +) / Double(targets.count)
        let nothing = targets.filter { $0 == 0 }.count
        let big = targets.filter { $0 >= 8 }.count
        print("wrote \(samples.count) samples to \(path)")
        print("  \(PositionFeatures.count) features + the visit's return, the stroke's own points, the")
        print("  discounted return, the player's own arithmetic, and which visit it came from")
        print("  from \(visits) visits and \(strokes) strokes over \(starts.count) positions"
              + " in \(String(format: "%.1f", Date().timeIntervalSince(start))) s")
        print(String(format: "  the points scored: mean %.2f, nothing %.0f%%, eight or more %.0f%%",
                     mean, 100 * Double(nothing) / Double(max(1, targets.count)),
                     100 * Double(big) / Double(max(1, targets.count))))
        if trouble > 0 { print("  ⚠️ \(trouble) positions stopped early") }
        return trouble == 0 ? 0 : 1
    }

    /// Plays positions out and says what the player did with them: the benchmark a learned value function
    /// has to beat, and the one a change to the player is measured against.
    static func measure(options: Options) -> Int32 {
        let starts = generatedPositions(count: options.positions, reds: options.reds,
                                        seed: options.seed)
        let start = Date()
        var visits = 0
        var strokes = 0
        var pots = 0
        var fouls = 0
        var points = 0
        var best = 0
        var trouble = 0
        var rollouts = 0
        var foulReasons: [String: Int] = [:]
        var foulsByKind: [String: Int] = [:]
        var strokesByKind: [String: Int] = [:]
        let learned = valueFunction(for: options)
        var random = SeededRandom(seed: options.seed ^ 0xC0FFEE)
        let unit: () -> Double = { random.unit() }

        for position in starts {
            let driver = FrameDriver(playerNames: ["A", "B"])
            driver.load(position)
            let players = [ComputerPlayer(playerIndex: 0, difficulty: options.difficulty),
                           ComputerPlayer(playerIndex: 1, difficulty: options.difficulty)]
            for player in players {
                player.valueOfPosition = learned
                dress(player, with: options, random: unit)
            }
            var striker = position.currentPlayer
            var strikerStartedOn = position.scores[striker]
            var steps = 0
            while !driver.game.state.frameOver, steps < 200 {
                steps += 1
                let state = driver.game.state
                let player = players[state.currentPlayer]
                let action = player.nextAction(for: driver)
                rollouts += player.rolloutsLastDecision
                guard ComputerMatch.apply(action, to: driver) else {
                    if !driver.game.state.frameOver { trouble += 1 }
                    break
                }
                if case .shoot = action {
                    strokes += 1
                    let kind: String
                    switch player.lastIntent {
                    case .pot: kind = "pot"
                    case .safety: kind = "safety"
                    case .escape: kind = "escape"
                    case .neural: kind = "the network's shot"
                    case nil: kind = "?"
                    }
                    strokesByKind[kind, default: 0] += 1
                    pots += (driver.lastStroke?.potted ?? []).filter { $0 != BallID.cue }.count
                    if let reason = driver.lastResult?.foul?.reason {
                        fouls += 1
                        foulReasons[reason, default: 0] += 1
                        foulsByKind[kind, default: 0] += 1
                    }
                }
                let now = driver.game.state
                if now.frameOver || now.currentPlayer != striker {
                    points += now.scores[striker] - strikerStartedOn
                    best = max(best, now.players[striker].highestBreak)
                    visits += 1
                    striker = now.currentPlayer
                    strikerStartedOn = now.scores[striker]
                    if now.frameOver { break }
                }
            }
        }

        let seconds = Date().timeIntervalSince(start)
        print([
            "positions           \(starts.count)",
            "visits              \(visits)  (\(String(format: "%.2f", Double(visits) / Double(max(1, starts.count)))) each)",
            "strokes             \(strokes)",
            "pots                \(pots)  (\(String(format: "%.0f", 100 * Double(pots) / Double(max(1, strokes))))% of strokes)",
            "fouls               \(fouls)  (per visit \(String(format: "%.2f", Double(fouls) / Double(max(1, visits)))))",
            "points a visit      \(String(format: "%.2f", Double(points) / Double(max(1, visits))))",
            "strokes a visit     \(String(format: "%.2f", Double(strokes) / Double(max(1, visits))))",
            "biggest visit       \(best)",
            "shots played out    \(rollouts)  (\(String(format: "%.0f", Double(rollouts) / Double(max(1, strokes)))) a decision)",
            "wall clock          \(String(format: "%.1f", seconds)) s",
        ].joined(separator: "\n"))
        for (reason, count) in foulReasons.sorted(by: { $0.value > $1.value }).prefix(6) {
            print("  foul: \(count) × \(reason)")
        }
        for (kind, count) in strokesByKind.sorted(by: { $0.value > $1.value }) {
            let bad = foulsByKind[kind] ?? 0
            print(String(format: "  %-8@ %6d strokes, %5d fouled (%.0f%%)",
                         kind as NSString, count, bad, 100 * Double(bad) / Double(max(1, count))))
        }
        if trouble > 0 { print("⚠️ \(trouble) positions stopped early") }
        return trouble == 0 ? 0 : 1
    }

    /// A player whose cue action is exact and the same player with an aim error are asked what they would
    /// What the cushions really do to a ball that arrives at an angle.
    ///
    /// The route finder aims at a cushion as if it were a mirror — a ball leaves at the angle it arrived at
    /// — and this table's cushion is deliberately **not** one: it holds the ball and turns it towards the
    /// normal, harder the harder it is struck, which is why two thirds of the routes it works out arrive
    /// and one third do not. What the cushion actually does is measured here rather than assumed, and the
    /// aim is worked out from the measurements.
    static func cushion(options: Options) -> Int32 {
        print("power  ball mm/s  incoming°  normal mm/s  outgoing°  out/in")
        for power in [0.2, 0.3, 0.45, 0.6, 0.8] {
            for degrees in [20.0, 30.0, 45.0, 60.0] {
                let theta = degrees * Double.pi / 180
                let driver = FrameDriver(playerNames: ["Cushion", "Cushion"])
                let start = Vec2(1200, Table.centreY)
                driver.game.withState { state in
                    state.ballsOnTable = [BallID.cue]
                    state.redsRemaining = 0
                    state.ballOn = .colourOfSequence(.black)
                    state.ballPositions[BallID.cue] = start
                    state.cueBallInHand = false
                    state.pending = nil
                }
                driver.syncWorldFromState()
                // At the left cushion, at `theta` from its normal.
                driver.shoot(angle: Double.pi - theta, power: power, side: 0, vertical: 0)
                guard let world = driver.world.ball(id: BallID.cue) else { continue }
                var previous = world.velocity
                var arrivalSpeed = 0.0
                var outgoing: Vec2?
                for _ in 0..<8000 {
                    driver.world.step(dt: 1.0 / 240.0)
                    guard let ball = driver.world.ball(id: BallID.cue) else { break }
                    let velocity = ball.velocity
                    // The bounce: the ball was going left and is now going right.
                    if velocity.x > 0, previous.x < 0 {
                        arrivalSpeed = abs(previous.x)
                        outgoing = velocity
                        break
                    }
                    previous = velocity
                }
                guard let outgoing else { continue }
                let out = atan2(abs(outgoing.y), abs(outgoing.x)) * 180 / Double.pi
                print(String(format: "%.2f   %8.0f   %8.0f   %10.0f   %8.1f   %.3f",
                             power, power * FrameDriver.maxPower, degrees,
                             arrivalSpeed, out, out / degrees))
            }
        }
        return 0
    }

    /// A player whose cue action is exact and the same player with an aim error are asked what they would
    /// do **at the same position**, over and over as a frame is played out. What this answers is the one
    /// thing the aim error is *for*: whether a player that knows it can miss chooses differently — plays
    /// safe where the exact player would go for the pot — as opposed to merely missing more often.
    static func choices(options: Options) -> Int32 {
        let starts = generatedPositions(count: options.positions, reds: options.reds,
                                        seed: options.seed)
        var random = SeededRandom(seed: options.seed ^ 0xC0FFEE)
        let unit: () -> Double = { random.unit() }
        var compared = 0
        var agreed = 0, safer = 0, braver = 0

        /// What a shot is for, in one word.
        func kind(_ intent: ShotIntent?) -> String {
            switch intent {
            case .pot: return "pot"
            case .safety: return "safety"
            case .escape: return "escape"
            case .neural: return "the network's shot"
            case nil: return "?"
            }
        }

        for position in starts {
            let driver = FrameDriver(playerNames: ["A", "B"])
            driver.load(position)
            let fallible = [ComputerPlayer(playerIndex: 0, difficulty: options.difficulty),
                            ComputerPlayer(playerIndex: 1, difficulty: options.difficulty)]
            let exact = [ComputerPlayer(playerIndex: 0, difficulty: options.difficulty),
                         ComputerPlayer(playerIndex: 1, difficulty: options.difficulty)]
            for player in fallible { dress(player, with: options, random: unit) }
            for player in exact { player.aimError = 0 }

            var striker = position.currentPlayer
            var steps = 0
            while !driver.game.state.frameOver, steps < 200 {
                steps += 1
                let state = driver.game.state
                let action = fallible[state.currentPlayer].nextAction(for: driver)
                if action.isAShot {
                    // Both are asked the same question about the same position. Asking costs a search each,
                    // which is why this is a check of its own rather than something the game does.
                    let asPlayed = kind(fallible[state.currentPlayer].lastIntent)
                    let asIfExact = kind(exact[state.currentPlayer].bestShot(for: driver)?.intent)
                    compared += 1
                    if asPlayed == asIfExact {
                        agreed += 1
                    } else if asIfExact == "pot" {
                        safer += 1
                    } else if asPlayed == "pot" {
                        braver += 1
                    }
                }
                guard ComputerMatch.apply(action, to: driver) else { break }
                if driver.game.state.frameOver || driver.game.state.currentPlayer != striker {
                    striker = driver.game.state.currentPlayer
                }
            }
        }

        func percent(_ part: Int) -> String {
            compared == 0 ? "—" : String(format: "%.0f%%", 100 * Double(part) / Double(compared))
        }
        print([
            "decisions compared   \(compared) over \(starts.count) positions",
            "the same choice      \(agreed) (\(percent(agreed)))",
            "the error made it    safer \(safer) times (\(percent(safer))), braver \(braver) times (\(percent(braver)))",
            "                     — a player that knows it can miss should be the safer one more often",
        ].joined(separator: "\n"))
        return 0
    }

    /// Two ways of judging a position, on the same positions.
    ///
    /// A single run of positions says very little: the game is deterministic but it is not stable — two
    /// value functions that differ in the fourth decimal place will choose different shots and end up in
    /// places a hundred points apart — so the only comparison worth making is a **paired** one. Each
    /// position is played twice, once with the player's own arithmetic and once with the learned value
    /// function, and what is compared is the difference within each position. The standard error printed
    /// with it is what says whether the difference is bigger than the game's own noise.
    static func compare(options: Options) -> Int32 {
        // Two things can be compared: how the player **judges a position** (the arithmetic against a
        // learned value function) and how far ahead it **searches** (`--challenger-depth`). The second
        // needs no model; the first does.
        let learned = valueFunction(for: options)
        let comparingDepth = options.challengerDepth != nil
        guard comparingDepth || learned != nil else {
            print("--ai-compare needs --learned and a model, or --challenger-depth")
            return 1
        }
        let challengerDepth = options.challengerDepth ?? options.depth ?? 3
        let starts = generatedPositions(count: options.positions, reds: options.reds,
                                        seed: options.seed)
        let start = Date()

        /// The first visit from a position: what the striker scores with it, and how many strokes it takes.
        func firstVisit(_ position: GameState,
                        judgingBy judge: ((PositionFeatures) -> Double)?,
                        depth: Int?) -> (points: Int, strokes: Int) {
            // The aim errors come from a generator seeded afresh for **each** visit, so that the two
            // judges are given the same run of good and bad cue actions: what is compared is then the
            // judging and nothing else.
            var random = SeededRandom(seed: options.seed ^ 0xC0FFEE)
            let unit: () -> Double = { random.unit() }
            let driver = FrameDriver(playerNames: ["A", "B"])
            driver.load(position)
            let players = [ComputerPlayer(playerIndex: 0, difficulty: options.difficulty),
                           ComputerPlayer(playerIndex: 1, difficulty: options.difficulty)]
            for player in players {
                player.valueOfPosition = judge
                dress(player, with: options, random: unit)
                // After the dressing: the depth the caller asked for is the one this visit is played at,
                // and `dress` has the run's own depth in it.
                if let depth { player.depth = depth }
            }
            let striker = position.currentPlayer
            let startedOn = position.scores[striker]
            var strokes = 0
            var steps = 0
            while !driver.game.state.frameOver, steps < 80 {
                steps += 1
                let action = players[driver.game.state.currentPlayer].nextAction(for: driver)
                guard ComputerMatch.apply(action, to: driver) else { break }
                if case .shoot = action { strokes += 1 }
                if driver.game.state.frameOver || driver.game.state.currentPlayer != striker { break }
            }
            return (driver.game.state.scores[striker] - startedOn, strokes)
        }

        var plainPoints = 0, learnedPoints = 0, plainStrokes = 0, learnedStrokes = 0
        var differences: [Double] = []
        var better = 0, worse = 0, level = 0

        for position in starts {
            let plain = firstVisit(position, judgingBy: comparingDepth ? learned : nil,
                                   depth: comparingDepth ? (options.depth ?? 1) : nil)
            let smart = firstVisit(position, judgingBy: learned, depth: comparingDepth ? challengerDepth : nil)
            plainPoints += plain.points
            learnedPoints += smart.points
            plainStrokes += plain.strokes
            learnedStrokes += smart.strokes
            let difference = Double(smart.points - plain.points)
            differences.append(difference)
            if difference > 0 { better += 1 } else if difference < 0 { worse += 1 } else { level += 1 }
        }

        let count = Double(max(1, differences.count))
        let mean = differences.reduce(0, +) / count
        let variance = differences.reduce(0) { $0 + ($1 - mean) * ($1 - mean) } / max(1, count - 1)
        let error = (variance / count).squareRoot()
        print([
            "positions           \(starts.count)",
            String(format: "points a visit      the player's own arithmetic %.3f, the learned value %.3f",
                   Double(plainPoints) / count, Double(learnedPoints) / count),
            String(format: "strokes a visit     %.2f and %.2f",
                   Double(plainStrokes) / count, Double(learnedStrokes) / count),
            String(format: "the difference      %+.3f points a visit (standard error %.3f)",
                   mean, error),
            "how often better    \(better) better, \(worse) worse, \(level) level",
            "wall clock          \(String(format: "%.1f", Date().timeIntervalSince(start))) s",
        ].joined(separator: "\n"))
        if abs(mean) < 2 * error {
            print("the difference is inside the noise: this many positions cannot tell them apart")
        }
        return 0
    }

    /// Whether a list of proposed escapes contains one that **ends without a foul**: each played out with
    /// the real physics on a copy of the frame.
    ///
    /// This is the question that matters, and it is not the same as reaching a ball on: an escape can meet
    /// a ball on and then put the cue ball in a pocket, and it can be a foul in a dozen other ways. What
    /// the player has to be able to do is get away with the stroke.
    private static func endsWithoutAFoul(_ candidates: [ShotCandidate],
                                         player: ComputerPlayer,
                                         driver: FrameDriver) -> Bool {
        for candidate in candidates {
            guard let outcome = player.playOutcome(of: candidate.shot, in: driver) else { continue }
            if outcome.foul == nil { return true }
        }
        return false
    }

    /// Whether the cheap geometry can be trusted: the lines it says reach a ball on, played out.
    /// The new-game question, driven the way the window drives it: the three modes, the difficulty, and
    /// Escape as the pause of a game between two computers.
    ///
    /// The question is the scene's — it is buttons on an overlay and not a rule of the game — so this is
    /// where it is checked, with no window open: the modes put the right number of computers in the right
    /// seats, and Escape stops a game between two of them where it stands.
    static func uiCheck(options: Options) -> Int32 {
        let scene = TableScene(size: CGSize(width: 1180, height: 760))
        scene.scaleMode = .resizeFill
        var trouble: [String] = []
        func check(_ condition: Bool, _ what: String) {
            if !condition { trouble.append(what) }
        }

        let boardScene = TableScene(size: CGSize(width: 900, height: 620))
        let boardView = SKView(frame: NSRect(origin: .zero, size: boardScene.size))
        boardView.presentScene(boardScene)
        boardScene.controller.game.withState { state in
            state.players[0].highestBreak = 8
            state.players[1].highestBreak = 17
        }
        boardScene.refresh(force: true)
        var highest = boardScene.highestBreaksOnScreen
        check(highest.labels == ["Highest break: 8", "Highest break: 17"],
              "the scoreboard shows each player's highest break (\(highest.labels))")
        let plates = boardScene.scoreBoardPlateFrames
        if highest.frames.count == 2, plates.count == 6 {
            check(highest.frames[0].maxY <= plates[0].minY
                    && highest.frames[1].maxY <= plates[5].minY,
                  "the highest-break labels are below their name plates")
            check(highest.frames[0].minX >= plates[0].minX
                    && highest.frames[0].maxX <= plates[0].maxX
                    && highest.frames[1].minX >= plates[5].minX
                    && highest.frames[1].maxX <= plates[5].maxX,
                  "the highest-break labels fit beneath their names at the minimum window width")
            check(boardScene.minimapPanelOnScreen.maxY <= highest.frames[1].minY,
                  "the highest-break labels stay clear of the minimap")
        }
        boardScene.controller.newFrame(startingPlayer: 0)
        boardScene.refresh(force: true)
        highest = boardScene.highestBreaksOnScreen
        check(highest.labels == ["Highest break: 0", "Highest break: 0"],
              "a new frame resets both highest-break labels")
        boardScene.controller.game.withState { $0.players[0].highestBreak = 24 }
        boardScene.controller.reRack()
        boardScene.refresh(force: true)
        check(boardScene.highestBreaksOnScreen.labels == ["Highest break: 0", "Highest break: 0"],
              "a re-rack resets both highest-break labels")

        var clock = 0.0
        var strokes = 0
        var wasRunning = false
        /// Lets the scene run for `seconds` of its own clock, with the main queue given its turns.
        func step(_ seconds: Double) {
            let until = clock + seconds
            while clock < until {
                clock += 1.0 / 120.0
                scene.update(clock)
                // Background decisions have a wall-clock budget. Advance the offscreen clock at the
                // same cadence as the app instead of spinning through simulated seconds faster than
                // the computer can answer.
                let frameDuration = 1.0 / 120.0
                let frameStart = Date()
                RunLoop.current.run(until: frameStart.addingTimeInterval(frameDuration))
                let remaining = frameDuration - Date().timeIntervalSince(frameStart)
                if remaining > 0 { Thread.sleep(forTimeInterval: remaining) }
                let running = scene.controller.mode == .simulating
                if running, !wasRunning { strokes += 1 }
                wasRunning = running
            }
        }

        // Two computers play each other, and Escape is the pause.
        scene.startNewGame(mode: .computerVersusComputer, difficulty: .medium)
        check(scene.computerOpponentIsOn, "a game between two computers has computers in it")
        check(!scene.controller.isAskingAboutANewGame, "and the question is put away")
        step(14)
        let played = strokes
        check(played > 0, "two computers play on their own (played \(played) strokes)")

        scene.escapePressed()
        check(scene.controller.isAskingAboutANewGame, "Escape asks the new-game question")
        check(scene.theGameIsPaused, "and pauses a game between two computers")
        let atThePause = strokes
        step(8)
        check(strokes == atThePause, "nothing is played while it is paused (played \(strokes - atThePause))")

        scene.keepPlaying()
        check(!scene.theGameIsPaused, "carrying on takes the pause off")
        check(!scene.controller.isAskingAboutANewGame, "and puts the question away")
        step(14)
        check(strokes > atThePause, "and the game goes on (played \(strokes - atThePause) strokes)")

        // The other two modes put the right number of computers in the seats, and the human one draws its
        // seat rather than always taking the same one.
        scene.startNewGame(mode: .humanVersusHuman)
        check(!scene.computerOpponentIsOn, "two people is no computer at all")
        var seatsSeen: Set<Int> = []
        for _ in 0..<40 {
            scene.startNewGame(mode: .humanVersusComputer, difficulty: .hard)
            check(scene.computerDifficulty == .hard, "the difficulty chosen is the one that plays")
            let computers = (0...1).filter { scene.isPlayingTheComputer($0) }.count
            check(computers == 1, "one person and one computer")
            if let seat = (0...1).first(where: { scene.isPlayingTheComputer($0) }) {
                seatsSeen.insert(seat)
            }
        }
        check(seatsSeen.count == 2, "and the computer's seat is drawn, not fixed (saw \(seatsSeen.sorted()))")

        // The Exact mode and its Deep Learned switch. The switch only changes the player in Exact: off is
        // the exact search, on is the exact network, and in Hard it is ignored.
        scene.startNewGame(mode: .computerVersusComputer, difficulty: .exact)
        check(scene.computerDifficulty == .exact, "the exact difficulty plays")
        check(!scene.computerIsDeepLearned, "and is the search player while the switch is off")
        if !scene.deepLearnedIsOn { scene.toggleDeepLearning() }
        check(scene.deepLearnedIsOn, "the Deep Learned switch turns on")
        scene.startNewGame(mode: .computerVersusComputer, difficulty: .exact)
        step(1)
        check(scene.computerIsDeepLearned, "and the exact player is the network")
        check(scene.theGameModeOnScreen.contains("Exact")
                && scene.theGameModeOnScreen.contains("Deep Learned: On"),
              "the mode is on the screen (\(scene.theGameModeOnScreen))")
        if let version = Models.deployedVersionLabel {
            check(scene.theGameModeOnScreen.contains(version),
                  "the deployed network version is on the screen (\(scene.theGameModeOnScreen))")
        }
        step(8)
        print("deep learned: on — the computer's last decision: \(scene.theComputerPlan)")
        if scene.deepLearnedIsOn { scene.toggleDeepLearning() }
        scene.startNewGame(mode: .computerVersusComputer, difficulty: .hard)
        step(1)
        check(!scene.computerIsDeepLearned, "the switch does nothing to Hard")
        check(scene.theGameModeOnScreen.contains("Hard"),
              "the mode on the screen follows the difficulty (\(scene.theGameModeOnScreen))")
        check(scene.theGameModeOnScreen.contains("Deep Learned: Off"),
              "and shows the switch as it is set (\(scene.theGameModeOnScreen))")

        // Watching: while the computer is at the table the mouse is the player's **own head** and their
        // feet are their own — and none of it touches the shot the computer is playing.
        func key(_ character: String, down: Bool) {
            guard let event = NSEvent.keyEvent(with: down ? .keyDown : .keyUp,
                                               location: .zero, modifierFlags: [], timestamp: 0,
                                               windowNumber: 0, context: nil,
                                               characters: character,
                                               charactersIgnoringModifiers: character,
                                               isARepeat: false, keyCode: 0) else { return }
            if down { scene.keyDown(with: event) } else { scene.keyUp(with: event) }
        }

        scene.startNewGame(mode: .computerVersusComputer, difficulty: .easy)
        step(8)
        check(scene.controller.isWatching, "the player is watching while the computer is at the table")
        // Its stroke is the **charged** one — a charge and the cue action it leaves behind — and not a ball
        // given a speed outright.
        var sawTheCueAction = false
        for _ in 0..<600 where !sawTheCueAction {
            step(0.05)
            if scene.controller.theChargedStrokePhase != "none" { sawTheCueAction = true }
        }
        check(sawTheCueAction, "the computer strikes the ball with the charged cue action")
        let aimBefore = scene.controller.aimAngle
        let feetBefore = scene.controller.playerPosition
        let yawBefore = scene.watchingYaw
        scene.steer(at: CGPoint(x: 400, y: 400), moved: CGPoint(x: 60, y: 0), flags: [])
        check(scene.controller.aimAngle == aimBefore, "looking about does not steer the computer's cue")
        check(scene.watchingYaw != yawBefore, "the mouse turns the watcher's own head instead")
        key("x", down: true)
        key("x", down: false)
        key("z", down: true)
        // Across the table rather than into it: a player's body is kept clear of the wood however hard
        // they walk at it, so walking *at* the table from the baulk end goes nowhere.
        scene.steer(at: CGPoint(x: 400, y: 400), moved: CGPoint(x: 80, y: 0), flags: [])
        key("z", down: false)
        let feetAfter = scene.controller.playerPosition
        check(feetAfter.distance(to: feetBefore) > 1,
              "holding Z walks the watcher about (\(Int(feetBefore.x)), \(Int(feetBefore.y)))"
                + " → (\(Int(feetAfter.x)), \(Int(feetAfter.y))), looking \(scene.viewMode)")
        let strokesBeforeWatching = strokes
        step(14)
        check(strokes > strokesBeforeWatching,
              "the computer plays on while the player walks about (played \(strokes - strokesBeforeWatching))")

        // And when it is the **player's** turn the mouse is the cue's again. The seat a human game gives the
        // computer is drawn, so this finds a game the human breaks in rather than waiting for the computer
        // to give the table up: the turn is the player's from the first stroke.
        var thePlayerBreaks = false
        for _ in 0..<40 where !thePlayerBreaks {
            scene.startNewGame(mode: .humanVersusComputer, difficulty: .easy)
            thePlayerBreaks = !scene.isPlayingTheComputer(0)
        }
        check(thePlayerBreaks, "a game against the computer can be found with the player breaking")
        if thePlayerBreaks {
            let table = Table3D()
            scene.table3D = table
            _ = scene.controller.placeCueBall(at: Vec2(600, Table.centreY))
            step(1)
            check(!scene.controller.isWatching, "the player is not watching when it is their own turn")
            let aim = scene.controller.aimAngle
            scene.steer(at: CGPoint(x: 400, y: 400), moved: CGPoint(x: 60, y: 0), flags: [])
            check(scene.controller.aimAngle != aim,
                  "on the player's own turn the mouse steers the cue again")

            // One Red in the open, on a fixed line clear of every colour and pocket, makes a legal miss
            // without a pot or a foul-and-miss question. Both turns are handed over by actual strokes.
            let humanAim = 0.9
            scene.controller.turnTheAim(by: humanAim - scene.controller.aimAngle)
            let cueAt = Vec2(600, Table.centreY)
            scene.controller.game.withState { state in
                state.ballsOnTable.subtract(BallID.firstRed...BallID.lastRed)
                state.ballsOnTable.insert(BallID.firstRed)
                state.redsRemaining = 1
                state.ballOn = .red
                state.nominatedColour = nil
                state.pending = nil
                state.ballPositions[BallID.cue] = cueAt
                state.ballPositions[BallID.firstRed] = cueAt
                    + Vec2(cos(humanAim), sin(humanAim)) * 700
            }
            scene.controller.load(scene.controller.game.state)
            step(0.05)
            func angleApart(_ a: Double, _ b: Double) -> Double {
                abs(atan2(sin(a - b), cos(a - b)))
            }
            let humanHeading = table.cameraYaw ?? humanAim
            let aimingAtRed: Bool
            if case .ball(let id)? = scene.controller.predictedFirstContact()?.contact {
                aimingAtRed = id == BallID.firstRed
            } else {
                aimingAtRed = false
            }
            check(aimingAtRed, "the handoff fixture's line reaches the Red before any other ball")
            let strokesBeforeTheMiss = strokes
            Shot(angle: humanAim, power: 0.18).play(on: scene.controller)
            for _ in 0..<800 where !scene.controller.isWatching { step(0.05) }
            check(strokes > strokesBeforeTheMiss && scene.controller.isWatching,
                  "the human's legal miss hands the table to the computer")
            check(scene.controller.lastStroke?.firstContacts == [BallID.firstRed]
                    && scene.controller.lastResult?.foul == nil,
                  "the handoff follows a legal contact, not a replayed foul and a miss "
                    + "(contacts \(scene.controller.lastStroke?.firstContacts ?? []), "
                    + "potted \(scene.controller.lastStroke?.potted ?? []), "
                    + "foul \(String(describing: scene.controller.lastResult?.foul)))")
            check(angleApart(table.cameraYaw ?? .infinity, humanHeading) < 1e-9,
                  "the human-to-computer handoff keeps the rendered heading")

            scene.steer(at: CGPoint(x: 400, y: 400), moved: CGPoint(x: -160, y: 0), flags: [])
            step(0.05)
            let spectatorHeading = scene.watchingYaw
            check(angleApart(spectatorHeading, humanHeading) > 0.1,
                  "the spectator deliberately turns before the computer plays")
            let strokesBeforeTheComputer = strokes
            var computerPlayed = false
            var computerAimedElsewhere = false
            var spectatorHeadingHeld = true
            for _ in 0..<2400 {
                step(0.05)
                if scene.controller.isWatching {
                    spectatorHeadingHeld = spectatorHeadingHeld
                        && angleApart(table.cameraYaw ?? .infinity, spectatorHeading) < 1e-9
                    computerAimedElsewhere = computerAimedElsewhere
                        || angleApart(scene.controller.aimAngle, spectatorHeading) > 0.1
                }
                if strokes > strokesBeforeTheComputer { computerPlayed = true }
                if computerPlayed, !scene.controller.isWatching, !scene.controller.ballsAreFalling {
                    break
                }
            }
            check(computerPlayed && computerAimedElsewhere,
                  "the computer really strikes, on a line different from the spectator's")
            check(spectatorHeadingHeld,
                  "the computer's cue and any in-hand framing never turn the spectator's camera")
            check(!scene.controller.isWatching
                    && angleApart(table.cameraYaw ?? .infinity, spectatorHeading) < 1e-9,
                  "the computer-to-human handoff keeps the spectator's rendered heading")
            let returnedAim = scene.controller.aimAngle
            scene.steer(at: CGPoint(x: 400, y: 400), moved: CGPoint(x: 60, y: 0), flags: [])
            check(scene.controller.aimAngle != returnedAim,
                  "deliberate mouse aiming still works after the handoff")
        }

        for what in trouble { print("⚠️ \(what)") }
        print(trouble.isEmpty
              ? "the new-game question: the three modes, the difficulty and the pause all behave"
              : "\(trouble.count) of the new-game question's behaviours are wrong")
        return trouble.isEmpty ? 0 : 1
    }

    ///
    /// The one thing the core's tests cannot reach: the window's own scene, driven with the computer at
    /// the table and no window open. It is the same scene the app runs, so what this checks is the whole
    /// of the integration — the decision is asked for off the main thread, the answer comes back, the cue
    /// is put on the ball and the stroke is played — rather than the pieces of it.
    static func computerCheck(options: Options) -> Int32 {
        let scene = TableScene(size: CGSize(width: 1180, height: 760))
        scene.scaleMode = .resizeFill
        // The computer takes the striker's seat: everything the frame asks for from here has to be
        // answered by it, beginning with where to put the cue ball. With `--both` it takes the other seat
        // too, and then the frame is played out entire, which is the whole of what needs checking.
        let aimError = options.cueAction
        scene.setComputerOpponent(true, difficulty: options.difficulty, playing: 0, aimError: aimError)
        if options.bothSeats {
            scene.setComputerOpponent(true, difficulty: options.difficulty, playing: 1,
                                      aimError: aimError)
        }
        guard scene.computerOpponentIsOn else { print("the computer did not take the table"); return 1 }

        let finish = Date().addingTimeInterval(90)
        let started = Date()
        var clock = 0.0
        var strokes = 0
        var wasRunning = false
        var trouble: String?
        var lastSignature = ""
        var lastProgress = Date()
        /// How many of the computer's own strokes ended with a ball it had struck coming back into its own
        /// cue: the stick is on the table while the balls run (`theComputerLooksAfterItsCue` takes it up),
        /// and every one of these is a foul the computer had no business playing.
        var strokesThatHitTheCue = 0

        while Date() < finish {
            clock += 1.0 / 120.0
            scene.update(clock)
            // The answer comes back on the main queue, so the queue has to be given its turn: this is a
            // run loop with nothing in it, which is all the scene needs.
            RunLoop.current.run(until: Date().addingTimeInterval(0.004))

            let controller = scene.controller
            let running = controller.mode == .simulating
            if running, !wasRunning { strokes += 1 }
            if !running, wasRunning, let stroke = controller.lastStroke,
               !stroke.ballsTheCueTouched.isEmpty {
                strokesThatHitTheCue += 1
            }
            wasRunning = running
            if controller.game.state.frameOver { break }
            // One stroke is the whole of what the check is for; once it is over and the table settled,
            // the turn is the other player's and this one has nothing more to do.
            if strokes >= 1, !running, !controller.ballsAreFalling {
                if !options.bothSeats, controller.game.state.currentPlayer != 0 { break }
            }
            // Nothing moving, nothing decided, nothing owed for eight seconds: it is stuck, and the whole
            // point of the check is to catch that rather than to hang.
            let signature = "\(strokes)|\(controller.mode)|\(controller.game.state.currentPlayer)"
                + "|\(controller.game.state.pending != nil)|\(controller.balls.filter(\.onTable).count)"
            if signature != lastSignature {
                lastSignature = signature
                lastProgress = Date()
            } else if Date().timeIntervalSince(lastProgress) > 8 {
                trouble = "nothing has happened for eight seconds"
                break
            }
        }

        let controller = scene.controller
        print([
            "the computer at the table   \(scene.computerOpponentIsOn ? "yes" : "no")",
            "the cue ball                \(controller.cueBall.map { "at \(Int($0.position.x)), \(Int($0.position.y)) \($0.onTable ? "on the table" : "off it")" } ?? "nowhere")",
            "strokes played              \(strokes)",
            "the balls                   \(controller.balls.filter(\.onTable).count) on the table",
            "scores                      \(controller.scores[0]) – \(controller.scores[1])",
            "the frame                   \(controller.isFrameOver ? "over" : "in play"), \(controller.ballOnDescription) on, \(controller.playerNames[controller.game.state.currentPlayer]) to play",
            "the referee                 \(controller.status)",
            "strokes that hit the cue    \(strokesThatHitTheCue) of \(strokes)",
            "wall clock                  \(String(format: "%.1f", Date().timeIntervalSince(started))) s",
        ].joined(separator: "\n"))
        if let trouble { print("⚠️ \(trouble)"); return 1 }
        return strokes >= 1 ? 0 : 1
    }

    ///
    /// Escapes are the one place the player still fouls, and there are two possible reasons for it — the
    /// search cannot find a shot that is there, or there is no shot to find. This tells the two apart. For
    /// positions with nothing on, every line the ray test verified is played out with the real physics and
    /// what happened to it is counted, along with the speculative shots that follow it in the list.
    static func escapeCheck(options: Options) -> Int32 {
        let starts = generatedPositions(count: options.positions, reds: options.reds,
                                        seed: options.seed)
        var escapeDecisions = 0
        var verifiedPlayed = 0, verifiedLegal = 0, verifiedPotted = 0
        var guessesPlayed = 0, guessesLegal = 0
        var noVerifiedLine = 0
        var nothingLegal = 0
        var foulsPlayed = 0, strokesPlayed = 0
        var visits = 0
        // The same decisions judged with the cushion routes and without them: the paired answer to whether
        // the routes are worth the rollouts they cost.
        var legalWithRoutes = 0, legalWithoutRoutes = 0, legalBeforeTheWork = 0
        var onlyWith = 0, onlyWithout = 0, neither = 0
        /// What the escape shots that fail actually did, and the powers they were played at: the question
        /// is whether the ones that foul are the ones that never got there.
        var escapesByOutcome: [String: Int] = [:]
        var escapesByPower: [Int: Int] = [:]
        let start = Date()
        var random = SeededRandom(seed: options.seed ^ 0xC0FFEE)
        let unit: () -> Double = { random.unit() }

        for position in starts {
            let driver = FrameDriver(playerNames: ["A", "B"])
            driver.load(position)
            let players = [ComputerPlayer(playerIndex: 0, difficulty: options.difficulty),
                           ComputerPlayer(playerIndex: 1, difficulty: options.difficulty)]
            for player in players { dress(player, with: options, random: unit) }
            var striker = position.currentPlayer
            var steps = 0
            // Played out, because this is where escapes happen: the positions a visit begins from are
            // almost never ones with nothing on, and the ones the game reaches are. Every decision the
            // player answers by escaping is taken apart.
            while !driver.game.state.frameOver, steps < 200 {
                steps += 1
                let state = driver.game.state
                let player = players[state.currentPlayer]
                let action = player.nextAction(for: driver)
                // `lastIntent` is only set by a stroke, so a decision that is a question — a colour to
                // nominate, a cue ball to place — would otherwise be counted as another escape of the
                // position the last stroke was played from.
                if action.isAShot, player.lastIntent == .escape {
                    escapeDecisions += 1
                    let targets = driver.game.legalFirstContacts()
                    let layout = BallLayout(state: state)
                    let candidates = ShotGenerator.escapes(layout: layout, targets: targets,
                                                           settings: player.settings)
                    if !candidates.contains(where: \.verifies) { noVerifiedLine += 1 }
                    var withoutSettings = player.settings
                    withoutSettings.cushionRoutes = false
                    let without = ShotGenerator.escapes(layout: layout, targets: targets,
                                                        settings: withoutSettings)
                    // And as the planner was **before** this turn's work: no routes, and the shorter list
                    // of escapes it used to play out. Two changes were made together, and this separates
                    // them.
                    var beforeSettings = withoutSettings
                    beforeSettings.escapeLimit = 20
                    let before = ShotGenerator.escapes(layout: layout, targets: targets,
                                                       settings: beforeSettings)
                    let withOne = endsWithoutAFoul(candidates, player: player, driver: driver)
                    let withoutOne = endsWithoutAFoul(without, player: player, driver: driver)
                    let beforeOne = endsWithoutAFoul(before, player: player, driver: driver)
                    if withOne { legalWithRoutes += 1 }
                    if withoutOne { legalWithoutRoutes += 1 }
                    if beforeOne { legalBeforeTheWork += 1 }
                    if withOne, !withoutOne { onlyWith += 1 }
                    if withoutOne, !withOne { onlyWithout += 1 }
                    if !withOne, !withoutOne { neither += 1 }
                    var anyLegal = false
                    for candidate in candidates {
                        guard let outcome = player.playOutcome(of: candidate.shot, in: driver) else {
                            continue
                        }
                        let legal = outcome.firstContact.map { targets.contains($0) } ?? false
                        if legal { anyLegal = true }
                        strokesPlayed += 1
                        if outcome.foul != nil { foulsPlayed += 1 }
                        let whatHappened = outcome.foul
                            ?? (legal ? "reached a ball on" : "hit nothing at all")
                        escapesByOutcome[whatHappened, default: 0] += 1
                        escapesByPower[Int((candidate.shot.power * 100).rounded()), default: 0] += 1
                        if candidate.verifies {
                            verifiedPlayed += 1
                            if legal { verifiedLegal += 1 }
                            if !outcome.potted.isEmpty { verifiedPotted += 1 }
                        } else {
                            guessesPlayed += 1
                            if legal { guessesLegal += 1 }
                        }
                    }
                    if !anyLegal { nothingLegal += 1 }
                }
                guard ComputerMatch.apply(action, to: driver) else { break }
                if driver.game.state.frameOver || driver.game.state.currentPlayer != striker {
                    visits += 1
                    striker = driver.game.state.currentPlayer
                }
            }
        }

        func percent(_ part: Int, _ whole: Int) -> String {
            whole == 0 ? "—" : String(format: "%.0f%%", 100 * Double(part) / Double(whole))
        }
        print([
            "escapes met                 \(escapeDecisions) over \(starts.count) positions",
            "lines the ray test verified \(verifiedPlayed) played out, "
                + "\(percent(verifiedLegal, verifiedPlayed)) reached a ball on, "
                + "\(percent(verifiedPotted, verifiedPlayed)) potted one",
            "the guesses after them      \(guessesPlayed) played out, "
                + "\(percent(guessesLegal, guessesPlayed)) reached a ball on",
            "no verified line at all     \(noVerifiedLine) positions",
            "nothing legal on offer      \(nothingLegal) positions — where the player has no choice but to foul",
            "routes on / off             \(legalWithRoutes) / \(legalWithoutRoutes) decisions with a legal"
                + " shot: \(onlyWith) only with them, \(onlyWithout) only without, \(neither) neither",
            "and before this turn's work \(legalBeforeTheWork) decisions had a legal shot",
            String(format: "of every shot tried        %.0f%% fouled", 100 * Double(foulsPlayed) / Double(max(1, strokesPlayed))),
            "wall clock                  \(String(format: "%.1f", Date().timeIntervalSince(start))) s",
        ].joined(separator: "\n"))
        print("every escape shot tried, by what it did:")
        for (what, count) in escapesByOutcome.sorted(by: { $0.value > $1.value }).prefix(5) {
            print(String(format: "  %6d × %@", count, what as NSString))
        }
        print("  played at: " + escapesByPower.sorted { $0.key < $1.key }
            .map { "\($0.key)% × \($0.value)" }.joined(separator: ", "))
        return 0
    }

    /// How far a ball really rolls for the speed it is struck at: the one number the shot arithmetic has
    /// to be calibrated against, measured from the physics rather than assumed.
    static func roll() -> Int32 {
        print("power   speed mm/s   travelled mm   speed needed to travel that far (the estimate)")
        for power in [0.05, 0.08, 0.1, 0.15, 0.2, 0.3, 0.5] {
            let driver = FrameDriver(playerNames: ["Roll", "Roll"])
            driver.game.withState { state in
                state.ballsOnTable = [BallID.cue]
                state.redsRemaining = 0
                state.ballOn = .colourOfSequence(.black)
                state.ballPositions[BallID.cue] = Vec2(60, Table.centreY)
                state.cueBallInHand = false
                state.pending = nil
            }
            driver.syncWorldFromState()
            let from = Vec2(60, Table.centreY)
            driver.shoot(angle: 0, power: power, side: 0, vertical: 0)
            driver.runStrokeToRest()
            guard let end = driver.cueBall?.position else { continue }
            let travelled = end.distance(to: from)
            let speed = power * FrameDriver.maxPower
            print(String(format: "%.2f    %6.0f      %8.0f       %8.0f",
                         power, speed, travelled, ShotGeometry.speedToTravel(travelled)))
        }
        return 0
    }

    /// Plays the shots the geometry proposes for one position and prints what each of them did: the tool
    /// for asking why the computer chose what it chose. The position is the one the shot tests use — the
    /// cue ball in the "D" and one Red dead on the line into the bottom-left corner pocket.
    static func probe() -> Int32 {
        let driver = FrameDriver(playerNames: ["Probe", "Probe"])
        driver.game.withState { state in
            state.ballsOnTable = [BallID.cue, BallID.firstRed, BallID.yellow, BallID.green,
                                  BallID.brown, BallID.blue, BallID.pink, BallID.black]
            state.redsRemaining = 1
            state.ballOn = .red
            state.ballPositions[BallID.firstRed] = Vec2(400, 400)
            state.ballPositions[BallID.cue] = Vec2(737, 737)
            state.cueBallInHand = true
            state.pending = .placeCueBallInD
        }
        driver.syncWorldFromState()
        _ = driver.placeCueBall(at: Vec2(737, 737))

        let settings = ShotGenerator.Settings()
        let layout = BallLayout(state: driver.game.state)
        let targets = driver.game.legalFirstContacts()
        let pots = ShotGenerator.pots(layout: layout, targets: targets, settings: settings)
        print("the geometry offers \(pots.count) pots and \(ShotGenerator.safeties(layout: layout, targets: targets, settings: settings).count) safeties from here")

        var toPlay: [(String, Shot)] = pots.prefix(4).map { ($0.intent.summary, $0.shot) }
        if let straight = pots.first {
            // Where the pot actually comes on, which is the number the estimate has to land under.
            for power in stride(from: 0.10, through: 0.20, by: 0.01) {
                var shot = straight.shot
                shot.power = power
                toPlay.append(("straight pot at power \(String(format: "%.2f", power))", shot))
            }
        }

        let computer = ComputerPlayer(playerIndex: 0)
        for (name, shot) in toPlay {
            guard let outcome = computer.playOutcome(of: shot, in: driver) else {
                print("\(name): could not be played")
                continue
            }
            let potted = outcome.potted.isEmpty ? "—" : outcome.potted.map { "\($0)" }.joined(separator: ",")
            print(name.padding(toLength: 42, withPad: " ", startingAt: 0)
                  + shot.describedForTheLog.padding(toLength: 52, withPad: " ", startingAt: 0)
                  + "potted \(potted.padding(toLength: 10, withPad: " ", startingAt: 0))"
                  + "foul \(outcome.foul ?? "—")"
                  + "  points \(outcome.points)"
                  + (outcome.cueBallPotted ? "  CUE BALL POTTED" : "")
                  + (outcome.opponentSnookered ? "  opponent snookered" : "")
                  + String(format: "  value %.2f", outcome.value))
        }
        return 0
    }

    /// Times the one thing the search spends its time on: playing a shot out on a copy of the frame.
    static func benchmark(shots count: Int) -> Int32 {
        let driver = FrameDriver(playerNames: ["Benchmark", "Benchmark"])
        guard driver.placeCueBall(at: Vec2(Table.baulkLineX - 200, Table.centreY)) else {
            print("could not place the cue ball")
            return 1
        }
        let player = ComputerPlayer(playerIndex: 0, difficulty: .medium)
        let shots = max(1, count)
        var played = 0
        let start = Date()
        for i in 0..<shots {
            // A spread of aims, so that the strokes are not all the same one: a shot that pots and a
            // shot that does not are not the same work.
            let angle = 2 * Double.pi * Double(i) / Double(shots)
            let shot = Shot(angle: angle, power: i % 3 == 0 ? 0.25 : 0.7)
            if player.valueOfPlaying(shot, in: driver) != nil { played += 1 }
        }
        let elapsed = Date().timeIntervalSince(start)
        let each = 1000 * elapsed / Double(shots)
        print(String(format: "%d shots played out in %.2f s — %.2f ms a shot", shots, elapsed, each))
        print(String(format: "a decision of 30 shots would be %.2f s; of 100 shots, %.2f s; of 300, %.2f s",
                     0.03 * each, 0.1 * each, 0.3 * each))
        return played == shots ? 0 : 1
    }
}
