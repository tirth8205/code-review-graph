*** Keywords ***
Open Login Page
    Go To    /login

Type Into
    [Arguments]    ${field}    ${text}
    Input Text    id:${field}    ${text}

Press Button
    [Arguments]    ${id}
    Click Button    id:${id}

Page Should Show
    [Arguments]    ${text}
    Page Should Contain    ${text}
