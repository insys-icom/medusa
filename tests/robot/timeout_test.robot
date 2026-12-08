*** Settings ***
Library    OperatingSystem

Metadata    medusa:for       $STAGE    $DUT1    $DUT2    $PORTS    IN    $RUNS
Metadata    medusa:deps      $DUT1    $DUT2    ANY $PORT IN $PORTS
Metadata    medusa:stage     $STAGE
Metadata    medusa:timeout   10,5,5
Metadata    medusa:retry     0


*** Variables ***
@{RUNS}      ${RUN1}
@{RUN1}      0    one    two    ${PORTS1}
@{PORTS1}    12    34    56
${STAGE}     ${None}
${DUT1}      ${None}
${DUT2}      ${None}
${PORTS}     ${None}
${PORT}      ${None}


*** Test Cases ***
Timeout Test - Ignore SIGINT
    Log    Test started - ignoring SIGINT

    Evaluate    __import__('signal').signal(__import__('signal').SIGINT, __import__('signal').SIG_IGN)

    Log    SIGINT is now ignored
    Sleep    60s

    Log    Test finished
