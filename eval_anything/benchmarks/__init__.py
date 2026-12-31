from .claw import ClawGeneral
from .deepswe import DeepSWE
from .featurebench import FeatureBenchFast
from .gdpval import GDPval
from .last_exam import LastExamDocker
from .terminal import TerminalBench

BENCHMARKS = {
    cls.name: cls
    for cls in (TerminalBench, FeatureBenchFast, DeepSWE, ClawGeneral, LastExamDocker, GDPval)
}
