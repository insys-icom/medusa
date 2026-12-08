*** Settings ***
Library    OperatingSystem

Metadata    medusa:for        $STAGE    $DUT1    $DUT2    $PORTS    IN    $RUNS
Metadata    medusa:deps       $DUT1    $DUT2    ANY $PORT IN $PORTS
Metadata    medusa:stage      $STAGE
Metadata    medusa:retry      1


*** Variables ***
@{RUNS}      ${RUN1}

# Targets:   STAGE    DUT1    DUT2    PORTS
@{RUN1}      0        one     two     ${PORTS1}

@{PORTS1}    12    34    56

# Set by medusa:for
${STAGE}     ${None}
${DUT1}      ${None}
${DUT2}      ${None}
${PORTS}     ${None}

# Set by medusa:deps
${PORT}      ${None}


*** Test Cases ***
Retry Test
    ${marker}=    Set Variable    ${CURDIR}/retry_marker.txt
    ${exists}=    Run Keyword And Return Status    File Should Exist    ${marker}

    IF    not $exists
        Create File    ${marker}
        Fail    Intentional failure on first attempt
    ELSE
        Remove File    ${marker}
        Log    Retry successful
    END
